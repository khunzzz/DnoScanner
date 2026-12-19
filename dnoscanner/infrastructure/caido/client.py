from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from dnoscanner.contracts.caido import CaidoFindingReceipt, CaidoHealth
from dnoscanner.domain.finding import Finding


class CaidoError(RuntimeError):
    pass


class CaidoClient:
    def __init__(
        self,
        endpoint: str,
        *,
        proxy_url: str,
        token: str | None = None,
        timeout_seconds: float = 5.0,
        verify: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._endpoint = _validate_url(endpoint, name="Caido endpoint", allow_path=True).rstrip("/")
        self._proxy_url = _validate_url(proxy_url, name="Caido proxy URL")
        self._token = token
        self._timeout = timeout_seconds
        self._verify = verify
        self._transport = transport

    async def login_as_guest(self) -> None:
        data = await self._query("mutation LoginAsGuest { loginAsGuest { token { accessToken } } }")
        login = data.get("loginAsGuest")
        if not isinstance(login, dict) or not isinstance(login.get("token"), dict):
            raise CaidoError("Caido guest login failed")
        token = login["token"].get("accessToken")
        if not isinstance(token, str) or not token:
            raise CaidoError("Caido returned an empty access token")
        self._token = token

    async def create_temporary_project(self, name: str) -> str:
        data = await self._query(
            """
            mutation CreateProject($input: CreateProjectInput!) {
              createProject(input: $input) { project { id } error { __typename } }
            }
            """,
            {"input": {"name": name, "temporary": True, "compressed": False}},
        )
        result = data.get("createProject")
        if (
            not isinstance(result, dict)
            or result.get("error") is not None
            or not isinstance(result.get("project"), dict)
        ):
            raise CaidoError("Caido could not create a project")
        project_id = str(result["project"].get("id", ""))
        if not project_id:
            raise CaidoError("Caido returned an empty project ID")
        selected = await self._query(
            "mutation SelectProject($id: ID!) { selectProject(id: $id) { error { __typename } } }",
            {"id": project_id},
        )
        selection = selected.get("selectProject")
        if not isinstance(selection, dict) or selection.get("error") is not None:
            raise CaidoError("Caido could not select the project")
        return project_id

    async def health(self) -> CaidoHealth:
        if self._token:
            data = await self._query("query Viewer { viewer { __typename } }")
            viewer = data.get("viewer")
            if not isinstance(viewer, dict):
                raise CaidoError("Caido returned no viewer")
            viewer_type = str(viewer.get("__typename", "unknown"))
        else:
            data = await self._query("query Health { __schema { queryType { name } } }")
            schema = data.get("__schema")
            if not isinstance(schema, dict) or not isinstance(schema.get("queryType"), dict):
                raise CaidoError("Caido returned no GraphQL schema")
            viewer_type = "unknown"
        return CaidoHealth(
            connected=True,
            endpoint=self._endpoint,
            viewer_type=viewer_type,
            proxy_url=self._proxy_url,
        )

    async def find_request_id(self, host: str, path: str) -> str | None:
        data = await self._query(
            """
            query Requests {
              requests(first: 100) {
                edges { node { id host path } }
              }
            }
            """,
            {"includeRequestRaw": False, "includeResponseRaw": False},
        )
        requests = data.get("requests")
        if not isinstance(requests, dict) or not isinstance(requests.get("edges"), list):
            raise CaidoError("Caido returned an invalid request list")
        for edge in reversed(requests["edges"]):
            if not isinstance(edge, dict) or not isinstance(edge.get("node"), dict):
                continue
            node = edge["node"]
            if node.get("host") == host and node.get("path") == path:
                request_id = str(node.get("id", ""))
                return request_id or None
        return None

    async def publish_finding(self, request_id: str, finding: Finding) -> CaidoFindingReceipt:
        query = """
        mutation CreateFinding($requestId: ID!, $input: CreateFindingInput!) {
          createFinding(requestId: $requestId, input: $input) {
            error { __typename }
            finding { id dedupeKey }
          }
        }
        """
        description = (
            f"DnoScanner finding: {finding.id}\n\n{finding.summary}\n\n"
            f"Demonstrated impact: {finding.demonstrated_impact or 'not assessed'}\n\n"
            f"Remediation: {finding.remediation}\n\n"
            f"Evidence IDs: {', '.join(str(item.evidence_id) for item in finding.evidence)}"
        )
        dedupe_key = f"dnoscanner:{finding.id}"
        data = await self._query(
            query,
            {
                "requestId": request_id,
                "input": {
                    "title": finding.title,
                    "description": description,
                    "reporter": "DnoScanner",
                    "dedupeKey": dedupe_key,
                },
            },
        )
        result = data.get("createFinding")
        if (
            not isinstance(result, dict)
            or result.get("error") is not None
            or not isinstance(result.get("finding"), dict)
        ):
            raise CaidoError("Caido rejected the finding")
        caido_id = str(result["finding"].get("id", ""))
        if not caido_id:
            raise CaidoError("Caido returned an empty finding ID")
        return CaidoFindingReceipt(
            finding_id=finding.id,
            caido_finding_id=caido_id,
            request_id=request_id,
            dedupe_key=dedupe_key,
        )

    async def _query(self, query: str, variables: dict[str, object] | None = None) -> dict[str, object]:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                verify=self._verify,
                trust_env=False,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    f"{self._endpoint}/graphql",
                    json={"query": query, "variables": variables or {}},
                    headers=headers,
                )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CaidoError(f"Caido API request failed: {type(exc).__name__}") from exc
        if not isinstance(payload, dict) or payload.get("errors"):
            raise CaidoError("Caido GraphQL request failed")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise CaidoError("Caido returned an invalid GraphQL response")
        return data


def _validate_url(value: str, *, name: str, allow_path: bool = False) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{name} must be an HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"{name} cannot contain credentials, query, or fragment")
    if not allow_path and parsed.path not in {"", "/"}:
        raise ValueError(f"{name} cannot contain a path")
    return value
