# 사내 LLM API 사용 안내 (Omniverse용)

## 받을 것
| 항목 | 설명 |
|---|---|
| `llm_client.py` | 호출 모듈 (표준 라이브러리만 사용) |
| `server.crt` | 서버 인증서 (`llm_client.py`와 같은 폴더에 둠) |
| `llm_config.json` | API 키 설정 파일 (배포자가 작성, 저장소에는 커밋하지 않음) |

- 서버 주소: `https://192.168.104.54/v1` (OpenAI 호환 API)
- 모델 이름: `qwen3.8-27b` (예전 이름 `gpt-oss-120b`로 보내도 같은 모델이 답함)

## 설정
### 배포용 (권장): 설정 파일에 키 넣기
아래 형식으로 `llm_config.json`을 만들어 `llm_client.py`, `server.crt`와 같은 폴더에 넣어 배포합니다.
```json
{"api_key": "<받은 키>"}
```
 팀원은 따로 설정할 필요가 없습니다.
- 소스 저장소에 올릴 때는 `llm_config.json`을 `.gitignore`에 넣어 키가 올라가지 않게 합니다
- 키는 고정 키 1개이며 만료되지 않습니다. 사내에서만 배포하고, 유출이 의심되면 관리자가 키를 교체한 뒤 새 `llm_config.json`으로 재배포합니다

### 개발자용: 환경 변수
환경 변수 `LLM_API_KEY`가 있으면 설정 파일보다 우선합니다.
```bat
:: Windows (한 번만 설정, 새로 연 창부터 적용)
setx LLM_API_KEY "<받은 키>"
```
```bash
# Linux
export LLM_API_KEY="<받은 키>"
```
연결 테스트: `python llm_client.py` → `정상`과 1~5 숫자(스트리밍 테스트)가 출력되면 성공.

## Kit 확장에서 사용
`llm_client.py`, `server.crt`, `llm_config.json` 세 파일을 확장 폴더 안(예: `exts/my.ext/my/ext/`)에 함께 복사합니다. 키 파일은 `llm_client.py`와 같은 폴더에서 찾습니다.
```python
import asyncio
import omni.ext
from .llm_client import chat

class MyExtension(omni.ext.IExt):
    def on_startup(self, ext_id):
        asyncio.ensure_future(self._ask())

    async def _ask(self):
        try:
            answer = await chat("USD에서 Xform과 Mesh의 차이를 설명해줘")
            print(answer)
        except Exception as e:
            print(f"LLM 호출 실패: {e}")
```
- `await chat(...)`로 호출하면 응답을 기다리는 동안 Kit UI가 멈추지 않습니다. UI 스레드에서 `chat_sync()`를 직접 부르면 응답이 올 때까지 화면이 멈춥니다.
- 대화를 이어가려면 OpenAI 형식 리스트를 넘깁니다:
  `await chat([{"role": "system", "content": "..."}, {"role": "user", "content": "..."}])`
- `reasoning_effort`: 지정 안 함(서버 기본 `"medium"`) / `"xhigh"`(가장 깊게 생각, 매우 느림. `"high"`는 서버에서 `"medium"`으로 처리) / `"low"`(빠름) / `"none"`(생각 없이 바로 답, 가장 빠름)
- `max_tokens`: 생각 + 답변 토큰 합계 (기본 16384, 서버 상한 32768). 작게 잡으면 생각하다가 답 없이 잘림
- `timeout`: 기본 1200초 (동시 20명이 몰려도 16384토큰은 약 1000초 안에 끝남)

## 스트리밍 (글자가 생성되는 대로 받기, 권장)
`chat()`은 답변이 다 만들어진 뒤 한 번에 돌려줘서 느리게 느껴집니다. `chat_stream()`은 생성되는 대로 조각을 줍니다.
```python
from .llm_client import chat_stream

async def _ask(self):
    self._label.text = "생각 중..."
    answer = ""
    async for piece in chat_stream("USD에서 Xform과 Mesh의 차이를 설명해줘"):
        answer += piece
        self._label.text = answer      # UI에 바로바로 표시
```
- 이미지·reasoning_effort 등 인자는 `chat()`과 같음: `chat_stream("이 화면 설명해줘", images=["shot.png"])`
- 모델은 먼저 생각한 뒤 답을 쓰므로 첫 글자까지 몇 초 걸림. 생각 과정을 보여주려면 `on_thinking=콜백` (`chat_stream()`에서는 메인 스레드에서 불리므로 콜백 안에서 UI를 바로 바꿔도 됨)
- `async for`를 중간에 `break`하면 서버도 생성을 멈춤 (취소 버튼 구현에 사용)
- Kit 밖 일반 스크립트: `for piece in chat_stream_sync("질문"): print(piece, end="", flush=True)`

## 이미지(스크린샷)와 함께 질문
```python
answer = await chat("이 화면에서 오류 원인이 뭐야?", images=["C:/temp/screenshot.png"])
answer = await chat("두 화면의 차이를 설명해줘", images=["before.png", "after.png"])
answer = await chat("이 그림 설명해줘", images=[png_bytes])   # 메모리의 PNG/JPEG bytes도 가능
```
- 형식: png, jpg, webp, gif, bmp. 요청당 최대 8장, 요청 전체 100MB 이하
- 큰 이미지는 토큰을 많이 써서 느려짐. 스크린샷은 긴 변 1920px 정도면 충분 (작은 글씨를 읽어야 하면 원본 유지)
- 대화를 이어갈 때 이미지는 `images=`를 준 그 질문에만 붙음. 이전 이미지를 다시 물어보려면 messages 리스트에 남겨두거나 다시 보냄

## 오류별 확인
| 증상 | 원인 |
|---|---|
| `401 Unauthorized` | API 키가 틀렸거나 설정되지 않음 (키가 교체됐다면 새 `llm_config.json`으로 바꿈) |
| `서버 인증서 파일이 없습니다` | `server.crt`가 `llm_client.py`와 같은 폴더에 없음 |
| `CERTIFICATE_VERIFY_FAILED` | `server.crt`가 서버 인증서와 맞지 않음 (서버 인증서가 바뀌었다면 새 `server.crt`로 교체) |
| 연결 시간 초과 | 사내망이 아니거나 서버가 절전/중지 상태 → 관리자에게 문의 |
| `502` / `503` / `504` 오류 | 서버가 GPU 장애 후 자동 복구 중일 수 있음(2~3분). 잠시 뒤 다시 요청 |
| `maximum context length` 오류 | 서버가 GPU 1장 축소 운영 중이라 질문+답변 합계가 32k 토큰으로 제한됨 → 대화 기록을 줄이거나 `max_tokens`를 낮춤 |
