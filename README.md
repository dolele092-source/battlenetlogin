# Battle.net 계정 전환기

여러 Battle.net 계정을 한 곳에서 관리하고 전환하는 Windows용 앱입니다. Battle.net 데스크톱 앱이 설치되어 있어야 합니다.

## 바로 다운로드 (Windows 포터블 `.exe`)

Python 설치 없이 아래 실행 파일만 받아서 더블클릭으로 바로 사용할 수 있습니다.

- **[BattleNetLoginSwitcher.exe 최신 버전 다운로드](https://github.com/dolele092-source/battlenetlogin/releases/latest/download/BattleNetLoginSwitcher.exe)**
- 전체 릴리스 목록: [Releases](https://github.com/dolele092-source/battlenetlogin/releases)

> **첫 실행 안내**: 개인 빌드 실행 파일(미서명) 특성상 처음 실행 시 Windows SmartScreen 경고가 뜰 수 있습니다. 이 경우 **`추가 정보` → `실행`**을 한 번 눌러주시면 이후부터는 바로 실행됩니다. 직접 소스를 확인해 실행하고 싶다면 아래 Python 설치 방법을 사용하세요.

## 설치 및 실행 (소스 / Python 패키지)

친구에게는 프로젝트 소스나 GitHub 저장소 링크를 공유하세요. Python 패키지로 설치하면 미서명 실행 파일을 다운로드할 때 발생하는 Windows SmartScreen 경고를 피할 수 있습니다. 압축한 소스는 수십 KB 수준이라 공유하기 쉽고, 누구나 코드를 확인할 수 있습니다. 실행에 필요한 라이브러리는 설치 과정에서 내려받습니다.

### 방법 1. uv로 실행 (추천)

PowerShell에서 `winget install --id=astral-sh.uv -e`를 실행해 uv를 설치하세요. [uv 설치 안내](https://docs.astral.sh/uv/getting-started/installation/)

새 PowerShell 창을 열고 `pyproject.toml`이 있는 폴더에서 실행하세요.

```powershell
uvx --from . bnet-switcher
```

프로젝트를 GitHub에 올렸다면 아래 명령에서 사용자와 저장소 이름을 바꿔 실행할 수 있습니다. Git이 설치되어 있어야 합니다.

```powershell
uvx --from "git+https://github.com/<사용자>/<저장소>.git" bnet-switcher
```

### 방법 2. Python과 pip로 설치

Python 3.11 이상이 필요합니다. `pyproject.toml`이 있는 폴더에서 실행하세요.

```powershell
pip install .
bnet-switcher
```

같은 Python 환경에서 `python -m bnet_switcher`로도 실행할 수 있습니다. Git과 Python이 설치되어 있으면 `pip install "git+https://github.com/<사용자>/<저장소>.git"`로 GitHub에서 바로 설치할 수 있습니다.

## 주요 기능

- **하이브리드 전환**은 선택한 계정의 저장된 세션을 먼저 복구합니다. 세션이 없거나 만료되어 로그인 창이 열리면 저장된 이메일과 비밀번호를 입력합니다.
- **Windows DPAPI**로 저장된 비밀번호와 세션의 인증 레지스트리 데이터를 현재 Windows 사용자 계정에 묶어 암호화합니다. 계정 및 설정은 기본적으로 `%LOCALAPPDATA%\BattleNetSwitcher`에 저장합니다.
- **기존 계정 가져오기**는 Battle.net 설정에 저장된 이메일을 계정 목록에 추가합니다.
- **스프레드시트 연결**은 계정 목록 파일을 읽기 전용으로 열어 새 계정을 추가하고 기존 정보를 갱신합니다.
- **최초 설정 백업 및 복구**는 Battle.net 설정 파일과 인증 레지스트리 값을 처음 변경하기 전에 백업합니다. Battle.net을 종료한 뒤 **설정 → 최초 원본 설정 복구**에서 복구할 수 있습니다.

## 첫 사용법

1. **기존 계정 가져오기**를 누르거나 **+ 계정 추가**로 계정을 등록합니다.
2. 자동 입력을 사용하려면 계정을 선택한 뒤 **수정**에서 비밀번호를 입력합니다.
3. **로그인 / 전환 (하이브리드)**을 누릅니다. 로그인 후 **현재 세션 저장**으로 세션을 저장할 수 있습니다. 이 작업은 Battle.net을 종료하므로 현재 로그인한 계정과 선택한 계정이 같은지 확인하세요.

세션을 유지하려면 전환기에서 계정을 바꾸세요. **전환 전 현재 활성 계정의 세션 자동 백업**을 켜면 전환기가 마지막으로 로그인한 계정의 세션을 저장합니다. 세션이 만료되면 다시 로그인해야 할 수 있습니다.

인증기 승인(2FA), 보안 확인 또는 캡차가 나타나면 Battle.net 창에서 직접 완료하세요.

## 스프레드시트 지원

| 형식 | 필요한 프로그램 |
| --- | --- |
| `.xlsx`, `.xlsm` (문서 열기 암호 포함) | 한셀·엑셀 없이 사용 가능 |
| `.csv` (UTF-8, CP949, EUC-KR) | 한셀·엑셀 없이 사용 가능 |
| `.cell`, `.ods` | 한컴오피스 한셀에서 읽기 전용으로 열기 |
| `.xls` | 한컴오피스 한셀 또는 Microsoft Excel에서 읽기 전용으로 열기 |

1. **스프레드시트 연결 → 파일 찾기**에서 계정 목록 파일을 선택합니다.
2. 문서 열기 암호가 있으면 **파일 암호**에 입력하고 **파일 불러오기 / 미리보기**를 누릅니다. 다음에 다시 사용할 암호는 **파일 암호 안전하게 기억 (DPAPI)**으로 저장할 수 있습니다.
3. 사용할 시트와 이메일 열을 지정합니다. 비밀번호, 별명, 태그, 메모 열은 필요에 따라 지정합니다. 미리보기의 비밀번호는 기본적으로 가려집니다. 비밀번호의 앞자리 0을 유지하려면 원본 파일에서 해당 셀을 텍스트로 저장하세요.
4. **연결 및 동기화**를 누릅니다. 원본 파일을 수정한 뒤 **파일 새로고침**을 누르면 변경 사항을 가져옵니다. 문서 암호를 기억하지 않았거나 암호가 바뀌었다면 새로고침 중에 입력할 수 있습니다.

**앱 시작 시 자동으로 새로고침**은 CSV, 암호 없는 Excel 파일(`.xlsx`, `.xlsm`), 문서 암호를 기억한 파일에 사용할 수 있습니다. **기존 계정 정보도 파일 기준으로 업데이트**를 켜면 이메일이 일치하는 계정에 파일의 비어 있지 않은 정보를 반영합니다. 파일에서 삭제한 계정은 앱에 남습니다. **연결 해제**는 파일 연결과 기억한 문서 암호를 지웁니다.

## 개발 및 테스트

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m bnet_switcher --smoke-test
.\.venv\Scripts\bnet-switcher-cli.exe --smoke-test
```

스모크 테스트는 임시 저장소에서 창과 Windows UI Automation을 초기화하고 성공하면 종료 코드 `0`을 반환합니다.

## 코드 서명 정책 (Code Signing Policy) & 라이선스

- **라이선스**: [MIT License](LICENSE)
- **코드 서명 정책**: [SECURITY.md](SECURITY.md)
- 본 오픈소스 프로젝트의 무료 코드 서명은 [SignPath.io](https://signpath.io/)에서 제공하며, 인증서는 [SignPath Foundation](https://signpath.org/)에서 발급합니다.
- 모든 릴리스 바이너리는 GitHub Actions(`.github/workflows/build-and-release.yml`)를 통해 공개 소스에서 자동 빌드되며, 사용자의 Battle.net 자격 증명과 세션 데이터는 외부 서버로 전송되지 않고 사용자 PC 내부(Windows DPAPI 암호화)에만 보관됩니다.
