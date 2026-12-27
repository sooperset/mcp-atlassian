# v0.25.1 문서 점검 결과

기존 주소 29개를 유지하고 모든 페이지를 구현과 대조했어요. 도구 98개의 문서를 다시 생성했어요. 설정 이름 134개와 서버 옵션 37개는 코드와 문서 양쪽에 빠지거나 남은 항목이 없어요. 관련 테스트 2,337개가 통과했어요.

**배포 전에 확인할 차이는 Cloud ID만 쓰는 `--check`예요.** 이 체크아웃은 사이트 URL이 없으면 검사 대상을 찾지 못해요. 요청에 따라 사용자 문서에는 수정 후 동작을 적었어요. 아래에 현재 실행 결과를 따로 남겼어요.

## 비교 기준

- `4621372`를 기준으로 첫 작업의 주제별 커밋 4개와 `c389553`의 미완성 파일 17개를 포함해 살펴봤어요. 서버 코드와 `README.md`는 그대로 뒀어요.
- [v0.25.0 변경 기록](https://github.com/sooperset/mcp-atlassian/releases/tag/v0.25.0)의 동작 변경 9개와 [v0.25.1 변경 기록](https://github.com/sooperset/mcp-atlassian/releases/tag/v0.25.1)의 설치 안내, 연결 검사, 짧은 도구 목록을 구분했어요.
- 그 뒤에 병합된 Cloud ID 경로(`9226731`), Jira 이미지 링크(`a478a67`), Confluence 중첩 목록(`50a2919`), Jira 댓글과 첨부 삭제(`4621372`)는 별도 단락에 모았어요. 버전을 고정한 사용자가 지원 시점을 알 수 있게 했어요.

## 페이지별 대조

첫 열의 경로는 `docs/` 기준이에요. 서버 코드는 `src/mcp_atlassian/` 기준이에요. 나머지 파일은 저장소 루트 기준이에요. 도구 페이지는 `servers/jira.py`와 `servers/confluence.py`의 등록 정보도 함께 봤어요.

| 페이지 | 틀리거나 빠진 내용 | 코드 근거 | 반영한 내용 |
| --- | --- | --- | --- |
| `index.mdx` | 처음 설치할 때 어디서 시작하고 성공을 어떻게 확인할지 불분명했어요. | `__init__.py`의 `main`, `check.py`의 `run_check`, 두 서비스의 `search` | 에이전트에 붙여 넣을 한 문장과 직접 설치 경로를 앞에 뒀어요. 첫 검색에서 사이트를 확인하게 했어요. |
| `agent-setup.mdx` | 검사에는 `@latest`를 쓰고 클라이언트는 버전을 지정하지 않았어요. Cloud 토큰 하나를 공유할 조건도 빠졌어요. | `__init__.py`의 파일 로딩, `check.py`의 서비스별 판정, `tests/unit/test_check_command.py` | 같은 버전과 절대 경로를 쓰게 했어요. 단일 제품, 공용 토큰, 제품별 PAT를 구분했어요. |
| `installation.mdx` | 설정 예시에 토큰을 직접 넣었고 VS Code와 Copilot CLI 형식이 섞였어요. | `pyproject.toml`의 실행 항목, `__init__.py`, `utils/credential_command.py`, 아래 클라이언트 명세 | 비공개 설정 파일을 검사한 뒤 등록하는 순서로 바꿨어요. `servers`, `mcpServers`, TOML을 나눴어요. 버전 고정과 토큰 명령은 `c9b4b01`로 분리했어요. |
| `authentication.mdx` | 범위가 지정된 토큰의 Cloud ID와 OAuth의 ID를 구분하기 어렵고 제품별 우선순위가 빠졌어요. | `utils/env.py`의 `get_cloud_id_from_env`, `jira/config.py`와 `confluence/config.py`의 `from_env`와 `api_url`, `utils/oauth.py`, `utils/oauth_setup.py` | 공통 ID와 개별 ID, URL 생략, 혼합 배포, 인증서, 기존 액세스 토큰과 앱 인증 순서를 설명했어요. |
| `configuration.mdx` | 클라이언트 안내가 중복됐어요. 빈 `TOOLSETS`의 기본값과 옵션 목록을 바로 알기 어려웠어요. | `__init__.py`의 Click 옵션, `utils/env.py`, `utils/toolsets.py`의 `get_enabled_toolsets`, `jira/config.py`와 `confluence/config.py` | 설치 예시는 한곳에 뒀어요. 환경 변수에 대응하는 옵션과 설정 우선순위를 적고 지난 버전의 예고를 없앴어요. |
| `tools-reference.mdx` | 기본 그룹과 전체 목록의 차이, 짧은 목록에서 숨은 도구를 호출하는 방법이 빠졌어요. | `utils/toolsets.py`, `servers/main.py`의 `_permitted_tools`, `servers/compact.py`의 `helpers`와 `resolve` | 미설정 시 25개 그룹, `default`는 6개 그룹 35개 도구라고 적었어요. `compact`는 선택 사항이며 별도 권한을 주지 않아요. |
| `guides/jql-guide.mdx` | 배포별 다음 페이지 요청법과 프로젝트 필터의 관계가 빠졌어요. | `jira/search.py`의 `search_issues`와 `_apply_projects_filter` | Cloud의 `page_token`과 Server/DC의 `start_at`을 나눴어요. 필드 조회와 다음 페이지 종료 조건을 넣었어요. |
| `guides/cql-guide.mdx` | 일반 검색의 재시도 조건과 결과 수 제한이 빠졌어요. | `servers/confluence.py`의 `search`, `confluence/search.py`의 `_query_content`와 `_and_spaces_filter` | 오류가 나면 `text`로 다시 검색해요. 빈 결과만으로는 재시도하지 않아요. 공간과 날짜로 범위를 줄이는 예를 넣었어요. |
| `guides/common-workflows.mdx` | 변경 이력에 `issue_keys` 배열을 넘겼어요. 일괄 생성과 복사 예시에도 확인 절차가 빠졌어요. | `servers/jira.py`의 `batch_get_changelogs`와 `batch_create_issues`, `confluence/pages.py`의 `copy_page` | 쉼표로 이은 키, 문자열로 인코딩한 JSON, 사전 검사, 복사할 때 빠지는 권한과 라벨을 적었어요. |
| `tools/jira-issues.mdx` | 전환 예시가 `transition_name`을 썼어요. 첨부 삭제와 부분 실패를 확인할 방법도 빠졌어요. | `servers/jira.py`의 `transition_issue`와 `update_issue`, `jira/attachments.py`의 `delete_attachment` | `transition_id`를 사용해요. 삭제 전에 이슈 소속을 확인하고 처리 결과와 실패 목록을 비교하게 했어요. |
| `tools/jira-search-fields.mdx` | `jira_search_fields` 예시에 지원하지 않는 `project_key`와 `issue_type`이 있었어요. | `servers/jira.py`의 `search_fields`와 `_to_values_only_payload`, `jira/search.py` | 키워드 예시로 바꾸고 하위 선택지가 있을 때의 반환 형태와 검색 필터 범위를 설명했어요. |
| `tools/jira-agile.mdx` | Cloud 보드와 스프린트의 다음 페이지 처리 차이가 빠졌어요. | `jira/search.py`의 `_cloud_board_issues`와 `get_sprint_issues` | 보드에서는 오프셋을 쓸 수 있어요. Cloud 스프린트의 다음 결과는 JQL과 토큰으로 찾도록 했어요. |
| `tools/jira-comments-worklogs.mdx` | 댓글 삭제 조건과 근무일 단위 해석이 빠졌어요. 변경 이력 인수도 틀렸어요. | `servers/jira.py`의 `edit_comment`와 `batch_get_changelogs`, `jira/comments.py`의 `delete_comment`, `jira/worklog.py` | `action`이 `delete`면 본문과 공개 범위를 빼요. 삭제 ID, 내부 댓글 제한, 초와 일 단위 차이를 적었어요. |
| `tools/jira-links-versions.mdx` | 에픽 연결 후 확인에 실패했을 때 재시도 기준이 없었어요. | `jira/epics.py`의 `link_issue_to_epic`, `servers/jira.py`의 `batch_create_versions` | 재시도 전에 실제 상위 이슈를 확인하게 했어요. 버전 도구의 인수는 유지했어요. |
| `tools/jira-attachments.mdx` | 텍스트와 이미지 반환 방식, 여러 파일의 합산 한도, 삭제 위치가 빠졌어요. | `jira/attachments.py`의 `get_issue_attachment_contents`, `utils/media.py`의 `AttachmentBudget` | 파일별 반환 형식과 호출당 50 MiB 한도를 적었어요. 업로드와 삭제는 `jira_update_issue`로 연결했어요. |
| `tools/jira-service-desk.mdx` | 요청 필드 인코딩과 대리 요청이 실패할 때의 선택지가 불분명했어요. | `servers/jira.py`의 `_parse_request_field_values`와 `create_customer_request` | 필수 값 조회, JSON 문자열 예시, `strict_on_behalf`의 효과를 추가했어요. |
| `tools/jira-forms-metrics.mdx` | Forms가 별도로 읽는 Cloud ID가 빠졌어요. | `jira/forms_api.py`의 `FormsApiMixin.__init__`, `jira/sla.py`의 `get_issue_sla` | Basic 인증에 필요한 `ATLASSIAN_OAUTH_CLOUD_ID`를 명시했어요. 계산 도구는 기존 등록을 유지했어요. |
| `tools/confluence-pages.mdx` | 공간 키만으로 이동하는 안내가 Cloud에도 적용되는 것처럼 보였어요. 복사와 접근 제한 변경의 영향도 모호했어요. | `confluence/pages.py`의 `move_page`, `copy_page`, `update_page_section`, `servers/confluence.py`의 `set_page_restrictions` | 목적지 페이지 ID를 쓰게 했어요. 복사 범위와 기존 제한을 전부 교체하는 동작을 밝혔어요. |
| `tools/confluence-search.mdx` | 빈 필터로 서버의 공간 범위를 넓힐 수 있는 것처럼 보였어요. | `confluence/search.py`의 `search`와 `_search_user_server_dc`, `servers/confluence.py`의 `search` | 공간 필터를 더 좁히는 방법과 일반 검색 예시를 정리했어요. 배포별 사용자 검색 차이도 확인했어요. |
| `tools/confluence-attachments.mdx` | 서버 파일 경로, 다운로드 경로 선택, 삭제가 거부됐을 때의 결과가 불분명했어요. | `confluence/attachments.py`, `servers/confluence.py`의 `delete_attachment`, `utils/io.py`의 `get_file_root` | 파일 경로와 제품별 기본값을 구분했어요. 전체 버전 삭제 전 확인과 거부 시 오류 처리를 적었어요. |
| `tools/confluence-comments.mdx` | 조회 수 예시에 없는 `period` 인수를 썼어요. 0회 해석에 주의가 필요했어요. | `servers/confluence.py`와 `confluence/analytics.py`의 `get_page_views` | `include_title`로 바꿨어요. 조회 실패도 0으로 보일 수 있다고 적었어요. |
| `tools/confluence-permissions.mdx` | Cloud 전용 안내와 인수는 맞았어요. 호출할 이름이 빠졌어요. | `confluence/permissions.py`의 `_require_cloud_permissions_api`와 두 조회 함수 | 기존 인수와 예시를 유지하고 등록된 도구 이름을 표시했어요. |
| `tools/confluence-templates.mdx` | Cloud 전용 안내와 인수는 맞았어요. 조회와 생성의 권한 차이가 잘 드러나지 않았어요. | `confluence/templates.py`의 `_require_cloud_templates_api`와 `create_page_from_template` | Cloud 제한을 유지했어요. 도구 이름과 읽기 전용 모드에서 막히는 생성 작업을 표시했어요. |
| `http-transport.mdx` | URL만 넣은 예시로는 기본 인증을 통과하지 못해요. 세션과 전달 헤더의 조건도 흩어져 있었어요. | `servers/main.py`의 `UserTokenMiddleware`, `_host_origin_defaults`, `_build_auth_provider`, `servers/dependencies.py`의 `_get_fetcher` | 로컬 기동과 상태 확인부터 안내해요. 사용자별 헤더, OAuth 프록시, 인증 대행, 세션, TLS, 공유 파일 범위를 구분했어요. |
| `compatibility.mdx` | 제품별 지원 여부와 실제 도구 목록을 구분하기 어려웠어요. 빈 stdio 설정은 이제 시작에 실패해요. | `servers/main.py`의 `_is_tool_supported_on_deployment`와 `_sanitize_schema_for_compatibility`, `scripts/mcp_wire_probe.py` | 목록에서 숨는 도구와 호출할 때 실패하는 도구를 나눴어요. 임시 값으로 목록을 확인하는 예와 별도 시험 서버에서만 쓰는 설정을 적었어요. |
| `advanced/sla-metrics.mdx` | 주기 시간과 해결 시간의 시작점이 바뀌어 있었어요. 첫 댓글도 응답으로 계산한다고 했어요. | `jira/sla.py`의 `_calculate_cycle_time`, `_calculate_resolution_time`, `_calculate_first_response_time`, `_calculate_time_in_status` | 생성, 진행 시작, 첫 상태 변경을 구분했어요. 시간 단위와 현재 상태에서 근무 시간 옵션이 미치는 영향도 설명했어요. |
| `advanced/docker-production.mdx` | 중복 예시에서 포트를 외부에 열고 서버 토큰만 전달했어요. 상태 확인만으로 권한을 알 수 없어요. | `Dockerfile`의 `USER`와 `ENTRYPOINT`, `servers/main.py`의 `health_check`, `utils/io.py`의 `default_files_dir` | Compose는 로컬에만 공개해요. Kubernetes에서는 상태 확인과 실제 읽기를 구분하고 복제본과 세션 조건을 적었어요. |
| `troubleshooting.mdx` | 로그인 실패, 요청 인증 실패, 도구가 안 보이는 경우가 섞여 있었어요. 등호 주변의 공백을 헤더 오류로 안내했어요. | `check.py`의 `_describe`, `utils/env.py`의 `get_custom_headers`, `utils/http.py`의 `_BoundedRetry`, `servers/main.py` | 증상별로 확인 순서를 적었어요. 헤더 구분자, 대기 시간, 잘린 다운로드와 부분 성공을 다뤘어요. |
| `migration-v1.md` | v1 이전 표만 있었어요. `legacy`가 현재 비어 있다는 설명과 v0.25 변경 내역이 빠졌어요. | `jira/worklog.py`, `jira/issues.py`, `servers/jira.py`, `utils/http.py`, `utils/toolsets.py`, `models/jira/adf.py`, `preprocessing/confluence.py` | v0.25.0, v0.25.1, 이후 병합분을 나눴어요. 기존 경로와 향후 도구 교체 표는 유지했어요. |

## 탐색과 설정 파일

| 파일 | 문제 | 근거 | 반영한 내용 |
| --- | --- | --- | --- |
| `docs.json` | 예전 메뉴와 검색 설정을 현재 스키마가 거부했어요. 이전 안내도 메뉴에 빠졌어요. | [Mintlify 구성 스키마](https://mintlify.com/docs.json), `docs/`의 실제 파일 | `navbar`와 `seo`에 맞추고 29개 페이지를 한 번씩 연결했어요. 이름이나 주소를 옮기지 않아 리디렉션은 필요 없어요. |
| `.env.example` | 기존 파일에는 설정 17개의 예시가 없었어요. 예를 들어 `STATELESS`와 제품별 OAuth 범위가 없었어요. | `jira/config.py`와 `confluence/config.py`, `utils/oauth.py`, `servers/main.py`, `scripts/check_config_docs.py` | 모든 이름을 설정 표와 맞췄어요. 기본값과 제품별 예외를 짧게 적었어요. |
| `docs/favicon.svg` | 경로와 파일 형식에 문제가 없었어요. | `docs.json`의 `favicon`과 XML 파서 | 기존 파일을 유지했어요. |
| `docs/_overrides/*.yaml`과 `scripts/templates/` | 중단된 작업이 인수 설명을 템플릿에 직접 넣었어요. 예시와 수정 위치가 달랐어요. | `scripts/generate_tool_docs.py`의 `load_overrides`와 `build_tool_docs` | 도구별 YAML에 설명을 모았어요. 등록되지 않은 인수명은 생성 단계에서 거부해요. 생성 결과를 그대로 저장했어요. |

## 직접 실행한 결과

| 검사 | 측정 결과 |
| --- | --- |
| 의존성 및 테스트 | `uv sync --frozen --all-extras --dev`로 Python 3.11.15 환경을 만들었어요. 설정, 인증, 전송, 도구, 검색, 댓글, 첨부, 문서 생성과 변환 관련 테스트 2,337개가 통과했어요. 잠긴 Authlib 의존성에서 지원 중단 경고가 1건 나왔어요. |
| 문서 생성 | `scripts/generate_tool_docs.py --check`가 도구 98개와 분류 14개, 그룹 25개를 확인했어요. 생성 결과와 저장된 파일이 같아요. |
| 설정 이름 | `scripts/check_config_docs.py`가 서버 소스에서 찾은 127개와 FastMCP 및 HTTPX에서 읽는 7개를 각각 설정 표와 예시 파일에 대조했어요. Click과 `--help`에서 얻은 옵션 37개도 설정 표와 같아요. 세 비교 모두 누락 0개, 초과 0개예요. |
| 예시와 링크 | JSON 코드 블록 59개, YAML 블록 2개 안의 문서 3개, TOML 1개, 환경 설정 19개를 파싱했어요. 셸 예시 16개는 `bash -n`을 통과했어요. 도구 예시 57건은 실제 입력 스키마와 맞아요. YAML 보조 파일 52개와 문서 머리말도 읽었어요. 내부 링크 91개 중 제목 위치를 지정한 42개까지 모두 대상이 있었어요. |
| 로컬 실행 | 격리된 환경에서 서버의 `--help`, `--version`, `--check`와 stdio 목록 조회를 실행했어요. 임시 Jira PAT로 읽기 도구 37개가 보였고 `jira_add_comment`는 없었어요. Streamable HTTP와 SSE에서 각각 `/healthz`는 200, 인증 없는 `/mcp`와 `/sse`는 401이었어요. 두 서버는 종료했어요. |
| 변경 파일 | `bash scripts/check-ci-paths.sh`, Ruff 검사와 포맷 확인, 변경한 Python 파일 4개의 mypy 검사가 통과했어요. 공백과 파일 끝, 파일 크기, 디버그 구문도 확인했어요. |

문서 검사에 `scripts/check_config_docs.py`를 추가한 커밋은 `b46827c`예요. 설정 안내에 숫자 없이 변수 이름만 바뀌어도 검사를 실행해요. 서버 옵션은 별칭과 검증 해제용 옵션을 따로 세었어요. 시험용 스크립트의 `MCP_READINESS_` 변수 7개와 자체 옵션은 호환성 페이지에 따로 적었어요.

### 같은 범위로 다시 실행하기

저장소 루트에서 다음 명령을 순서대로 실행해요. 테스트 경로의 중괄호는 Bash와 Zsh에서 펼쳐져요.

```bash
uv sync --frozen --all-extras --dev
uv run --frozen --all-extras --dev python scripts/generate_tool_docs.py --check
uv run --frozen --all-extras --dev python scripts/check_config_docs.py
bash scripts/check-ci-paths.sh
uv run --frozen pytest \
  tests/unit/test_{check_command,main_transport_selection,mcp_wire_probe,check_config_docs,generate_tool_docs}.py \
  tests/unit/servers/test_{compact,compact_users,tool_policy_contract,jira_server,confluence_server,main_server,oauth_proxy_build}.py \
  tests/unit/utils/test_{env,environment,tools,toolsets,credential_command,proxy,http}.py \
  tests/unit/jira/test_{config,comments,attachments,search,worklog,sla}.py \
  tests/unit/confluence/test_{config,comments,attachments,search,cloud_routes}.py \
  tests/unit/models/test_adf.py tests/unit/preprocessing/test_preprocessing.py -q
```

## 구현에서 발견한 차이

**실행으로 재현했어요.** 사이트 URL을 비우고 가짜 사용자명과 토큰, `JIRA_CLOUD_ID=sample-jira`와 `ATLASSIAN_CLOUD_ID=sample-site`를 줬어요. `JiraConfig.api_url`은 `/ex/jira/sample-jira`, `ConfluenceConfig.api_url`은 `/ex/confluence/sample-site/wiki`를 만들었어요. 같은 환경에서 `--check`는 `No service configured`를 출력하고 1로 끝났어요. `check.py`의 `run_check`가 두 URL만 보고 대상을 골라요. 한쪽에만 URL이 있으면 다른 쪽을 빠뜨릴 수도 있어요. 실제 사이트에 요청하지 않았어요.

**아래는 코드를 읽고 판단했어요.** 각 상황을 실제 서비스에서 재현하지는 않았어요. 서버 동작은 변경하지 않았어요.

| 위치 | 관찰한 동작과 영향 |
| --- | --- |
| `servers/dependencies.py`의 `_get_fetcher`와 `check.py` | 토큰 명령은 처음 도구를 쓸 때 실행해요. `--check`는 이 경로를 거치지 않아요. 명령으로 토큰을 가져오면 클라이언트에서 읽기로 확인하도록 했어요. |
| `jira/forms_api.py`의 `FormsApiMixin.__init__` | 일반 Jira 요청에 쓰는 새 Cloud ID 설정만으로는 Forms의 ID를 채우지 못해요. OAuth 설정이나 `ATLASSIAN_OAUTH_CLOUD_ID`를 별도로 읽어요. |
| `jira/issues.py`와 `servers/jira.py`의 `batch_create_issues` | 일부 행의 생성이나 재조회가 실패하면 로그만 남을 수 있어요. 반환 목록이 짧아도 성공 문구가 나와요. 전체 재시도는 중복 생성을 일으킬 수 있어요. |
| `confluence/pages.py`의 `move_page` | 공간 키만 줘도 입력 검사를 통과해요. Cloud 요청에는 대상 페이지 ID만 전달해요. 공간 키만으로는 목적지가 전달되지 않아요. |
| `confluence/analytics.py`의 `get_page_views` | 401과 403 이외의 조회 실패도 0회로 반환할 수 있어요. 이 값 하나로 미사용 페이지를 판정하기 어려워요. |
| `servers/jira.py`의 `get_issue`와 두 제품의 `search` | `comment_limit` 설명에는 `null`도 가능하다고 적혀 있지만 스키마는 정수만 받아요. 검색 인수 설명과 달리 빈 값으로 서버 필터를 끌 수 없어요. 생성 문서에는 실제 제약을 적었어요. |
| `utils/toolsets.py`와 `utils/oauth.py` | 로그는 v0.22에 기본 그룹이 바뀐다고 예고하지만 현재도 미설정 시 전체를 선택해요. OAuth 함수 설명과 달리 직접 준 액세스 토큰을 먼저 시도해요. |
| `scripts/mcp_wire_probe.py`의 `probe` | 시험 서버에서 도구가 오류를 반환해도 결과에 `is_error`만 기록하고 정상 종료할 수 있어요. 두 읽기의 결과를 각각 확인하도록 했어요. |

## 확인하지 못한 범위

- 이 체크아웃과 잠금 파일로 시험했어요. 배포된 패키지나 이미지를 새로 설치하지 않았어요. 전체 테스트 모음, 실제 Cloud와 Server/DC 로그인, OAuth 승인, TLS 인증서 교체, 실데이터 변경과 삭제는 실행하지 않았어요.
- 클라이언트 설정은 등록 명령의 도움말과 [VS Code](https://code.visualstudio.com/docs/agents/reference/mcp-configuration), [Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers), [Codex](https://developers.openai.com/codex/mcp/), [Cursor](https://cursor.com/docs/context/mcp), [Autohand](https://docs.autohand.ai/working-with-autohand-code/cli-reference)의 명세와 대조했어요. 실제 앱에 등록하지 않았어요. Docker와 Autohand 실행 파일도 없었어요. [컨테이너 실행](https://docs.docker.com/reference/cli/docker/container/run/), [Compose 기동](https://docs.docker.com/reference/cli/docker/compose/up/), [상태 확인](https://docs.docker.com/reference/cli/docker/compose/ps/) 명령은 공식 문서로 확인했어요. 컨테이너와 Kubernetes는 배포하지 않았어요.
- Mintlify 실행 파일과 잠긴 설치본이 없어 `npx --offline --no-install mint broken-links`가 `ENOTCACHED`로 끝났어요. 사이트 빌드와 실제 렌더링은 미확인이에요. 공식 스키마 검사와 로컬 파일 및 제목 대조로 링크를 확인했어요. 외부 사이트의 로그인 뒤 화면은 확인하지 않았어요.
- `pre-commit run --files`는 로컬에 없는 외부 훅을 내려받는 단계에서 멈췄어요. 잠금 파일 밖의 의존성을 설치하지 않도록 네트워크 설치를 막고 실행했어요. 잠긴 버전으로 개별 검사를 실행했지만 외부 훅 전체를 통과한 것으로 세지 않았어요.
- 설정 검사는 지금 쓰는 환경 변수 읽기 함수와 제품별 접두어 형식을 인식해요. 새 방식으로 이름을 조합하면 검사기도 갱신해야 해요. 의존성 설정 7개는 명시한 목록으로 대조해요. 이름 검사가 기본값이나 설정 설명까지 검증하지는 않아요.

## 별도로 제안하는 변경

`README.md`는 수정하지 않았어요. 수동 설치 예시는 비공개 설정 파일의 절대 경로와 `--check`를 쓰면 토큰을 클라이언트 설정에 복사할 필요가 없어요. 범위가 지정된 Cloud 토큰은 지원 버전과 Cloud ID 안내로 연결하고, Server/DC 사용자는 제품별 실제 URL도 바꾸도록 안내하면 좋아요. Jira 댓글과 첨부 삭제는 지원 버전을 함께 표시하는 편이 좋아요.

`CONTRIBUTING.md`의 검사 표는 아직 숫자가 바뀔 때만 설정 문서를 검사한다고 적혀 있어요. 이번 검사 변경에 맞춰 설정 문서는 이름만 바꿔도 검사한다고 고칠 수 있어요. 요청 범위 밖이라 파일은 유지했어요.
