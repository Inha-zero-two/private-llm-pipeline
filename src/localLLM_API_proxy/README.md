# 내부 테스트용 Llama 어댑터

사용 가능한 CUDA GPU의 총 VRAM이 7GiB 이상이면 로컬에서 실행하고, 그 외 환경에서는
`https://satisshin.top:4000`의 원격 서버를 사용합니다.
macOS, CUDA GPU가 없는 환경, GPU VRAM이 7GiB보다 작은 환경은 원격으로 실행됩니다.
원격 접속은 HTTPS만 허용하며 공인 CA 인증서와 도메인을 검증합니다.

`llama_wrapper.py`의 `EXPERIMENTAL_BUILD = True`는 원격 클라이언트가 병렬 요청을 지원함을
`LocalLLMRunner`에 알립니다. Runner는 기본 4개까지 독립 요청을 동시에 전송하며,
`LocalLLMRunner(max_concurrent_requests=8)`처럼 상한을 바꿀 수 있습니다.
플래그를 `False`로 바꾼 뒤 새 Runner를 만들면 요청을 하나씩 처리합니다. 네이티브 모델은 항상 직렬화합니다.
직접 wrapper를 사용할 때도 같은 원격 인스턴스를 여러 스레드에서 호출할 수 있습니다.
한 동기 호출 자체가 여러 요청을 생성하지는 않으므로, 사례별 병렬 호출은 [Runner 가이드](../../docs/local-llm-runner.md#병렬-실험)를 참고하세요.

원격 전송은 전용 이벤트 루프의 공유 `httpx.AsyncClient`로 실행하며, wrapper의 공개 호출은 동기 방식 그대로입니다.
Runner의 타임아웃·중지는 헤더 대기와 본문 수신을 포함한 해당 전송만 취소하며 공유 클라이언트를 종료하지 않습니다.
일시적 연결 오류 뒤에도 같은 인스턴스를 다시 사용할 수 있습니다. `request()`는 기존처럼 최대 3회 재시도하고,
`manual_request()`와 `regen()`의 연결 오류는 호출자에게 전달합니다.
`close()`는 진행 중인 전송을 취소하고 소켓·클라이언트·이벤트 루프를 순서대로 정리합니다.

스트림의 종료 신호 또는 EOF와 취소가 겹쳐도 이미 시작한 비동기 연결 반납은 끝까지 기다립니다. 반납 도중 취소되어 연결 풀 슬롯이 남는 문제를 막으며, 일반 수신·요청 대기는 기존처럼 취소할 수 있습니다.
테스트용 `transport=`에는 `httpx.AsyncBaseTransport` 또는 비동기 핸들러를 지원하는 `httpx.MockTransport`를 전달합니다.

## 설치

이 README가 있는 폴더에서 진행하세요. 저장소 루트라면 먼저 `cd src/localLLM_API_proxy`를 실행합니다.
가상환경을 만든 뒤 그 안의 Python으로 설치하는 방식을 권장합니다.

### 1. 가상환경 구성

Windows:

```powershell
python -m venv .venv
```

Linux/macOS:

```bash
python3 -m venv .venv
```

### 2. 설치 스크립트 실행

Windows:

```powershell
.venv\Scripts\python.exe install.py
```

Linux/macOS:

```bash
.venv/bin/python install.py
```

`python install.py`만 실행해도 설치기 폴더의 `.venv`를 자동 생성·재사용해 그 안에 설치합니다. 다른 가상환경이 활성화되어 있어도 기본 설치 대상은 이 `.venv`이며, 사전 활성화는 필요하지 않습니다.
다른 기존 가상환경을 사용하려면 `python install.py --venv "C:\path\to\venv"`로 지정하세요.

CUDA 환경에서는 공식 CUDA wheel을 먼저 사용하고, 맞는 wheel이 없으면 설치된 CUDA Toolkit·C++ 컴파일러로 빌드합니다.
빌드 도구가 없거나 설치에 실패하면 오류를 알려줍니다. 로컬 실행용 GGUF 모델은 별도로 준비합니다.
GPU 번호를 설치 때 직접 고를 필요는 없습니다. 설치기는 보이는 CUDA GPU 중 총 VRAM이 7GiB 이상인 장치를 확인해 호환 빌드를 설치하며, 실행 GPU를 저장·고정하지 않습니다.

## 인증키 배치

다른 앱에서 가져다 쓸 때는 `llama_wrapper.py`를 실행 파일(`app.py`) 옆에 복사하세요.
별도 가상환경에서 사용한다면 그 환경에도 `httpx==0.28.1`이 필요합니다.
로컬 추론용 네이티브 패키지는 위 설치 스크립트의 `--venv` 옵션으로 해당 환경에 설치합니다.
전달받은 키 파일은 실행할 Python 파일 옆이나 하위 폴더에 복사합니다.
```text
my_app/
├─ app.py
├─ llama_wrapper.py
└─ keys/
   └─ llama_api_key_01.key
```

현재 작업 폴더가 아니라 **실행한 Python 파일의 폴더**를 기준으로 그 하위폴더까지 찾습니다.
그곳에 키가 없으면 **`llama_wrapper.py`가 있는 폴더와 하위 폴더**에서 검색.
저장소에서 모듈을 테스트할 때는 이 폴더(`src/localLLM_API_proxy/`)에
`llama_api_key_01.key` 같은 인증키 파일 배치. 키 검색은 래퍼에서 처리하므로 LocalLLMRunner에 경로를 지정할 필요 없음.
로컬 실행시에는 키를 확인하지 않습니다.

## 호출

```python
from contextlib import closing
from llama_wrapper import Llama

with closing(Llama(model_path="models/gemma.gguf", n_ctx=65536)) as llm:
    response = llm.create_chat_completion(
        messages=[{"role": "user", "content": "대한민국의 수도는 어디야?"}],
        max_tokens=512,
        temperature=0.2,
    )
    print(response["choices"][0]["message"]["content"])
```

GPU가 있어도 원격 서버만 사용하려면 `Llama(backend="remote")`로 생성합니다. 이때는 로컬 모델 파일이 필요하지 않습니다.

로컬 호출 시에는 보이는 적격 GPU 중 첫 번째를 골라 GPU 하나만 사용합니다. 직접 고르려면 `Llama(model_path="models/gemma.gguf", main_gpu=1)`처럼 지정하세요.
`CUDA_VISIBLE_DEVICES`로 제한하면 보이는 순서의 논리 번호를 사용하므로 첫 장치는 `main_gpu=0`입니다. 필터는 설치·실행 모두 같은 값으로 Python 프로세스 시작 전에 적용하세요.
기본 자동 모드에서 지정한 번호의 GPU가 존재하지 않거나 총 VRAM이 7GiB 미만이면 원격으로 실행합니다.

`response`는 dict입니다. 주요 필드는 다음과 같습니다.

| 접근 방법 | 의미 |
| --- | --- |
| `response["choices"][0]["message"].get("content")` | 최종 답변 |
| `response["choices"][0]["finish_reason"]` | 종료 이유. `stop`은 정상 종료, `length`는 생성 한도 도달 |
| `response["usage"]` | `prompt_tokens` 입력 / `completion_tokens` 생성 / `total_tokens` 합계 |
| `response["model"]`, `response["id"]` | 모델 이름과 요청 ID |
| `response.get("timings", {})` | 서버의 속도·캐시·MTP 통계. 원본 라이브러리에는 보장되지 않음 |

원격 서버에서 답변을 실시간으로 받을 때 기본적으로 `include_usage=True`로 토큰 사용량을 요청하고
`enable_thinking=False`로 본문 응답 요청. 서버별 설정은 이 래퍼에서 처리하므로
호출자는 원본 라이브러리와 같은 `messages`, `stream`, `max_tokens` 인자 사용 가능.
호출자가 지정한 `stream_options`와 `chat_template_kwargs`는 기본값보다 우선 적용.

추론은 `response["choices"][0]["message"].get("reasoning_content")`로 확인합니다. `reasoning_content`, `tool_calls`(도구), 스트림의 `delta`는 해당 기능 사용 시에만 생길 수 있습니다. 요청이 성공해도 답변이 비어 있으면 해당 필드와 토큰 한도를 확인하세요.

특정 키는 `Llama(server_token_file="keys/llama_api_key_02.key")`처럼 상대 경로로, 또는 `Llama(server_token_file=r"C:\keys\llama_api_key_02.key")`처럼 절대 경로로 지정할 수 있습니다.
상대 경로는 현재 작업 폴더가 아닌 **실행한 Python 파일의 폴더**를 기준으로 해석합니다.

## 예제

```powershell
.venv\Scripts\python.exe -m example.example_chat
.venv\Scripts\python.exe -m example.example_completion
.venv\Scripts\python.exe -m example.example_stream
.venv\Scripts\python.exe -m example.example_json
```

예제용 인증키는 이 폴더 또는 `example/keys/`에 복사. 상위 `컴종설/keys/`는 자동 검색 대상에서 제외.
`example/example_chat.py`는 전체 응답과 최종 답변을 출력합니다.
