"""사내 LLM 서버(Qwen3.8-27B) 호출 모듈 - Omniverse Kit 확장용.

- 외부 패키지가 필요 없음 (Python 표준 라이브러리만 사용, Kit 내장 Python에서 동작)
- async 함수라서 Kit UI를 멈추지 않음 (네트워크 호출은 별도 스레드에서 실행)
- chat()/chat_sync(): 답변을 한 번에 받음 / chat_stream()/chat_stream_sync(): 생성되는 대로 받음
- 도구 호출(tool calling) 지원: complete()가 content와 tool_calls를 담은 message 딕셔너리를 반환
- 이미지 입력 지원: images=[경로 또는 PNG/JPEG bytes] (스크린샷 등, 요청당 최대 8장)
- API 키 우선순위: api_key=... 인자 > 환경 변수 LLM_API_KEY > 같은 폴더의 llm_config.json
  (배포 시에는 llm_config.json에 키를 넣어 함께 배포하고, 소스 저장소에는 커밋하지 않음)
"""
import asyncio
import base64
import json
import os
import socket
import ssl
import urllib.error
import urllib.request

BASE_URL = os.environ.get("LLM_BASE_URL", "https://192.168.104.54/v1")
MODEL = "qwen3.8-27b"  # 서버는 예전 이름 "gpt-oss-120b"도 같은 모델로 받음
_DIR = os.path.dirname(os.path.abspath(__file__))
_CERT = os.environ.get("LLM_CA_CERT", os.path.join(_DIR, "server.crt"))
_CONFIG = os.path.join(_DIR, "llm_config.json")
_MAX_IMAGES = 8


def _config_key():
    try:
        with open(_CONFIG, encoding="utf-8") as f:
            return json.load(f).get("api_key")
    except FileNotFoundError:
        return None


def _api_key(api_key):
    key = api_key or os.environ.get("LLM_API_KEY") or _config_key()
    if not key:
        raise RuntimeError(f"API 키가 없습니다: {_CONFIG} 또는 환경 변수 LLM_API_KEY를 설정하세요")
    return key


def _ssl_context():
    if not os.path.isfile(_CERT):
        raise RuntimeError(f"서버 인증서 파일이 없습니다: {_CERT} (llm_client.py와 같은 폴더에 두거나 환경 변수 LLM_CA_CERT로 지정)")
    ctx = ssl.create_default_context(cafile=_CERT)
    # Python 3.13+는 기본으로 엄격 검사(VERIFY_X509_STRICT)를 켜서, key usage 항목이 없는 사내 자체 서명
    # 인증서를 거부한다. 엄격 플래그만 끄고 인증서 검증·호스트 확인은 그대로 유지.
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return ctx


def _error_text(err):
    """서버 오류 본문(dict 또는 문자열)에서 사람이 읽을 메시지만 꺼낸다."""
    if isinstance(err, str):
        try:
            err = json.loads(err)
        except ValueError:
            return err[:2000]
    if isinstance(err, dict):
        inner = err.get("error", err)  # {"error": {"message": ...}} 또는 {"message": ...}
        if isinstance(inner, dict) and inner.get("message"):
            return str(inner["message"])[:2000]
        if isinstance(inner, str):
            return inner[:2000]
    return json.dumps(err, ensure_ascii=False)[:2000]


def _http_error(e):
    body = e.read().decode("utf-8", "replace")
    return RuntimeError(f"LLM 서버 오류 {e.code}: {_error_text(body)}")


def _post(path, payload, api_key, timeout):
    ctx = _ssl_context()
    req = urllib.request.Request(
        BASE_URL + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise _http_error(e) from None


# ---------------------------------------------------------------- 이미지

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}


def _sniff_mime(data):
    """bytes 앞부분(시그니처)으로 이미지 형식 판별."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"BM":
        return "image/bmp"
    raise ValueError("이미지 bytes 형식을 알 수 없습니다 (png/jpg/webp/gif/bmp)")


def _image_part(img):
    """파일 경로(str/PathLike) 또는 이미지 bytes -> OpenAI 형식 image_url 항목."""
    if isinstance(img, (bytes, bytearray, memoryview)):
        data = bytes(img)
        mime = _sniff_mime(data)
    else:
        path = os.fspath(img)
        mime = _MIME.get(os.path.splitext(path)[1].lower())
        if not mime:
            raise ValueError(f"지원하지 않는 이미지 형식: {path} (png/jpg/webp/gif/bmp)")
        with open(path, "rb") as f:
            data = f.read()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}


def _attach_images(messages, images):
    """마지막 user 메시지에 이미지들을 붙임 (원본 messages는 바꾸지 않음)."""
    if isinstance(images, (str, bytes, bytearray, memoryview, os.PathLike)):
        images = [images]  # 한 장만 넘긴 경우
    images = list(images)
    if len(images) > _MAX_IMAGES:
        raise ValueError(f"이미지는 요청당 최대 {_MAX_IMAGES}장입니다 (받은 수: {len(images)})")
    messages = [dict(m) for m in messages]
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content")
            parts = list(content) if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            m["content"] = [_image_part(i) for i in images] + parts
            return messages
    raise ValueError("이미지를 붙일 user 메시지가 없습니다")


# ---------------------------------------------------------------- 호출

def complete_sync(messages, *, tools=None, tool_choice="auto", images=None, reasoning_effort=None,
                  max_tokens=16384, temperature=None, api_key=None, timeout=1200):
    """동기 호출. 응답 message 딕셔너리 전체를 반환 (content, tool_calls 포함).
    Kit UI 스레드에서는 쓰지 말고 complete()를 사용.

    messages: 문자열 하나 또는 OpenAI 형식 messages 리스트.
    tools: OpenAI 형식 도구 정의 리스트. 모델이 도구를 고르면 message["tool_calls"]에 담겨 온다.
    images: 이미지 파일 경로 또는 이미지 bytes (한 장 또는 리스트, 최대 8장). 마지막 user 메시지에 붙음.
    max_tokens: 생각(추론) 토큰 + 답변 토큰 합계. 너무 작으면 생각하다가 답 없이 잘림 (서버 상한 32768).
    reasoning_effort: None(서버 기본 "medium") / "xhigh"(가장 깊게, 느림. "high"는 "medium"으로 처리)
                      / "low"(빠름) / "none"(생각 없이 바로 답).
    timeout(초): 동시 20명이 몰리면 16384토큰 생성에 최대 약 1000초. 시간 초과로 끊으면 서버도 생성을 중단함.
    """
    key = _api_key(api_key)
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if images:
        messages = _attach_images(messages, images)
    payload = {"model": MODEL, "messages": messages, "max_tokens": max_tokens}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if temperature is not None:
        payload["temperature"] = temperature
    data = _post("/chat/completions", payload, key, timeout)
    choice = data["choices"][0]
    message = choice["message"]
    if not message.get("content") and not message.get("tool_calls") and choice.get("finish_reason") == "length":
        raise RuntimeError(f"답변 전에 토큰 한도(max_tokens={max_tokens})에 도달했습니다. max_tokens를 늘리거나 reasoning_effort를 낮추세요")
    return message


def chat_sync(messages, **kwargs):
    """동기 호출. 답변 문자열만 반환 (답이 비면 빈 문자열). Kit UI 스레드에서는 chat()을 사용."""
    return complete_sync(messages, **kwargs).get("content") or ""


async def complete(messages, **kwargs):
    """complete_sync의 비동기 버전 (Kit UI를 멈추지 않음). 도구 호출 루프에서 사용."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: complete_sync(messages, **kwargs))


async def chat(messages, **kwargs):
    """chat_sync의 비동기 버전. 답변 문자열을 반환."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: chat_sync(messages, **kwargs))


# ---------------------------------------------------------------- 스트리밍 (new_client.py 방식 + 도구 호출)

def _merge_tool_call(calls, delta):
    """스트림으로 조각나서 오는 tool_calls 델타를 index별로 이어 붙인다.
    index가 없는 서버도 있다: 그때는 새 id가 오거나, 인자가 이미 붙은 호출 뒤에 이름이 오면 새 호출로 보고,
    그 밖의 조각(인자 조각 등)은 직전 호출에 이어 붙인다."""
    i = delta.get("index")
    if i is None:
        fn = delta.get("function") or {}
        last = calls[-1] if calls else None
        new = (last is None
               or (delta.get("id") and last["id"] and delta["id"] != last["id"])
               or (fn.get("name") and last["function"]["arguments"]))
        i = len(calls) if new else len(calls) - 1
    while len(calls) <= i:
        calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
    cur = calls[i]
    if delta.get("id"):
        cur["id"] = delta["id"]
    fn = delta.get("function") or {}
    name = fn.get("name")
    if name:
        cur_name = cur["function"]["name"]
        cur["function"]["name"] = name if (not cur_name or name.startswith(cur_name)) else cur_name + name
    if fn.get("arguments"):
        cur["function"]["arguments"] += fn["arguments"]


def complete_stream_sync(messages, *, tools=None, tool_choice="auto", images=None, reasoning_effort=None,
                         max_tokens=16384, temperature=None, api_key=None, timeout=1200,
                         on_text=None, on_thinking=None, _stop=None, _on_open=None):
    """스트리밍 동기 호출. 생성되는 대로 on_text(답변 조각) / on_thinking(생각 조각)을 부르고,
    끝나면 complete_sync()와 같은 message 딕셔너리(content, tool_calls)를 반환한다.
    콜백은 이 함수를 실행하는 스레드에서 불린다 (Kit에서는 complete_stream()을 사용).
    _stop(threading.Event) / _on_open(응답 객체를 받는 함수): 다른 스레드에서 취소할 때 사용 (_abort 참고).
    """
    key = _api_key(api_key)
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if images:
        messages = _attach_images(messages, images)
    payload = {"model": MODEL, "messages": messages, "max_tokens": max_tokens, "stream": True}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if temperature is not None:
        payload["temperature"] = temperature
    ctx = _ssl_context()
    req = urllib.request.Request(
        BASE_URL + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "Accept": "text/event-stream"},
    )
    content, calls, finish = [], [], None
    try:
        r = urllib.request.urlopen(req, context=ctx, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise _http_error(e) from None
    with r:
        if _on_open is not None:
            _on_open(r)
        for raw in r:  # 서버가 보내는 SSE 한 줄씩
            if _stop is not None and _stop.is_set():
                break  # 연결을 닫으면 서버도 생성을 중단함
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue  # 빈 data 줄 (keep-alive)
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue  # JSON이 아닌 하트비트 등: 받은 답변을 버리지 않고 건너뜀
            if not isinstance(obj, dict):
                continue
            if obj.get("error"):  # 생성 도중 서버 오류 (OOM, 컨텍스트 초과 등)
                raise RuntimeError(f"LLM 서버 오류 (스트리밍 중): {_error_text(obj)}")
            for choice in obj.get("choices") or []:
                delta = choice.get("delta") or {}
                thinking = delta.get("reasoning_content") or delta.get("reasoning")
                if thinking and on_thinking:
                    on_thinking(thinking)
                text = delta.get("content")
                if text:
                    content.append(text)
                    if on_text:
                        on_text(text)
                for tc in delta.get("tool_calls") or []:
                    _merge_tool_call(calls, tc)
                finish = choice.get("finish_reason") or finish
    message = {"role": "assistant", "content": "".join(content)}
    calls = [c for c in calls if c["function"]["name"]]
    for n, c in enumerate(calls):
        c["id"] = c["id"] or f"call_{n}"
    if calls:
        message["tool_calls"] = calls
    if not message["content"] and not calls and finish == "length":
        raise RuntimeError(f"답변 전에 토큰 한도(max_tokens={max_tokens})에 도달했습니다. max_tokens를 늘리거나 reasoning_effort를 낮추세요")
    return message


class _Canceller:
    """다른 스레드에서 스트리밍을 즉시 끊는다. 다음 줄을 기다리며 블록된 읽기도 소켓을 닫아 깨운다."""

    def __init__(self):
        import threading
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._resp = None

    def opened(self, resp):
        with self._lock:
            self._resp = resp
            stopped = self.stop.is_set()
        if stopped:  # 연결이 열리기 전에 이미 취소됨
            self._abort(resp)

    def cancel(self):
        with self._lock:
            self.stop.set()
            resp = self._resp
        if resp is not None:
            self._abort(resp)

    @staticmethod
    def _abort(resp):
        try:
            sock = resp.fp.raw._sock  # http.client 응답 -> SocketIO -> (SSL) socket
        except AttributeError:
            return  # 이미 닫혔거나 내부 구조가 다름: 다음 줄이 올 때 _stop으로 멈춤
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        # Windows는 shutdown만으로는 블록된 recv가 깨지지 않는다: OS 소켓을 실제로 닫는다
        # (close()는 응답 객체가 참조를 들고 있어 닫히지 않으므로 _real_close 사용)
        try:
            sock._real_close()
        except Exception:
            pass


async def complete_stream(messages, *, on_text=None, on_thinking=None, **kwargs):
    """complete_stream_sync의 비동기 버전 (Kit 확장용).
    on_text / on_thinking 콜백은 이벤트 루프(Kit 메인 스레드)에서 불리므로 그 안에서 UI를 바로 바꿔도 된다.
    이 코루틴이 취소되면 연결을 바로 닫아 서버 생성도 멈춘다.
    """
    loop = asyncio.get_running_loop()
    canceller = _Canceller()

    def relay(cb):
        if cb is None:
            return None
        return lambda piece: loop.call_soon_threadsafe(cb, piece)

    try:
        return await loop.run_in_executor(None, lambda: complete_stream_sync(
            messages, on_text=relay(on_text), on_thinking=relay(on_thinking),
            _stop=canceller.stop, _on_open=canceller.opened, **kwargs))
    finally:
        canceller.cancel()


def chat_stream_sync(messages, **kwargs):
    """동기 스트리밍 제너레이터 (new_client.py와 같은 사용법). 답변 조각(str)을 생성되는 대로 yield.

        for piece in chat_stream_sync("질문", on_thinking=lambda t: print(t, end="")):
            print(piece, end="", flush=True)

    반복을 중간에 멈추면(break) 연결이 끊기고 서버도 생성을 중단함. Kit UI 스레드에서는 chat_stream()을 사용.
    """
    import queue
    import threading
    q = queue.Queue()
    canceller = _Canceller()
    end = object()

    def worker():
        try:
            complete_stream_sync(messages, on_text=q.put, _stop=canceller.stop, _on_open=canceller.opened, **kwargs)
            q.put(end)
        except BaseException as e:  # 오류는 호출한 쪽에서 다시 발생시킴
            q.put(e)

    threading.Thread(target=worker, daemon=True).start()
    try:
        while True:
            item = q.get()
            if item is end:
                break
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        canceller.cancel()


async def chat_stream(messages, **kwargs):
    """답변 조각을 생성되는 대로 받는 async 제너레이터 (new_client.py와 같은 사용법).

        async for piece in chat_stream("질문"):
            label.text += piece
    """
    q = asyncio.Queue()
    end = object()

    async def run():
        try:
            await complete_stream(messages, on_text=q.put_nowait, **kwargs)
            q.put_nowait(end)
        except BaseException as e:  # 오류는 호출한 쪽에서 다시 발생시킴
            q.put_nowait(e)

    task = asyncio.ensure_future(run())
    try:
        while True:
            item = await q.get()
            if item is end:
                break
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        task.cancel()


if __name__ == "__main__":  # 연결 테스트: python llm_client.py
    print(chat_sync("연결 테스트입니다. '정상'이라고만 답하세요."))
    for piece in chat_stream_sync("스트리밍 테스트입니다. 1부터 5까지 한 줄에 하나씩 세어주세요."):
        print(piece, end="", flush=True)
    print()
