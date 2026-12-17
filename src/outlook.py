"""Outlook カレンダーから当日の予定を取得するモジュール.

認証: Client Credentials Flow（アプリケーション権限）
- GitHub Actions: OIDC (Federated Identity Credentials)
- ローカル: Client Secret
"""

import asyncio
import json
import os
import re
import urllib.request
from datetime import date, datetime, timedelta, timezone

from azure.identity import ClientAssertionCredential, ClientSecretCredential
from kiota_abstractions.api_error import APIError
from msgraph import GraphServiceClient
from msgraph.generated.models.free_busy_status import FreeBusyStatus
from msgraph.generated.models.response_type import ResponseType
from msgraph.generated.users.item.calendar_view.calendar_view_request_builder import (
    CalendarViewRequestBuilder,
)

JST = timezone(timedelta(hours=9))

MAX_RETRIES = 3

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

_GRAPH_AUTH_HINT = (
    "Graph API が 401 を返しました。Client Credentials Flow では "
    "Microsoft Graph の「アプリケーション」権限 Calendars.Read と管理者の同意が必要です。"
    " 委任された権限のみ設定している場合は README の Azure 設定手順を確認してください。"
)


def _get_github_oidc_token() -> str:
    """GitHub Actions が発行する OIDC トークンを取得する."""
    request_url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    request_token = os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    url = f"{request_url}&audience=api://AzureADTokenExchange"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {request_token}"})
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)["value"]


def _build_credential() -> ClientAssertionCredential | ClientSecretCredential:
    """認証情報を生成する.

    GitHub Actions では OIDC、ローカルでは Client Secret を使用する。
    """
    tenant_id = os.environ["AZURE_TENANT_ID"]
    client_id = os.environ["AZURE_CLIENT_ID"]

    if os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL") and os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        return ClientAssertionCredential(
            tenant_id=tenant_id,
            client_id=client_id,
            func=_get_github_oidc_token,
        )

    client_secret = os.environ.get("AZURE_CLIENT_SECRET")
    if client_secret:
        return ClientSecretCredential(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
        )

    raise RuntimeError(
        "Azure 認証情報がありません。GitHub Actions では OIDC、ローカルでは AZURE_CLIENT_SECRET を設定してください。"
    )


def _build_client() -> GraphServiceClient:
    """Graph API クライアントを生成する（アプリケーション権限）."""
    client = GraphServiceClient(
        credentials=_build_credential(),
        scopes=["https://graph.microsoft.com/.default"],
    )
    client.request_adapter.base_url = client.request_adapter.base_url.rstrip("/")
    return client


async def _fetch_events(client: GraphServiceClient, user_id: str, start: str, end: str) -> list[dict]:
    """calendarView エンドポイントから予定を取得する."""
    query_params = CalendarViewRequestBuilder.CalendarViewRequestBuilderGetQueryParameters(
        start_date_time=start,
        end_date_time=end,
        select=["id", "subject", "start", "end", "isCancelled", "responseStatus", "showAs"],
        orderby=["start/dateTime asc"],
    )
    request_config = CalendarViewRequestBuilder.CalendarViewRequestBuilderGetRequestConfiguration(
        query_parameters=query_params,
    )
    request_config.headers.add("Prefer", 'outlook.timezone="Asia/Tokyo"')

    result = await client.users.by_user_id(user_id).calendar_view.get(
        request_configuration=request_config,
    )

    events: list[dict] = []
    if result and result.value:
        for event in result.value:
            if event.is_cancelled:
                continue
            if not event.response_status or event.response_status.response not in {
                ResponseType.Accepted,
                ResponseType.Organizer,
            }:
                continue
            if event.show_as in {FreeBusyStatus.Free, FreeBusyStatus.Tentative}:
                continue
            events.append(
                {
                    "id": event.id or "",
                    "subject": _CONTROL_CHARS.sub("", event.subject or ""),
                    "start": datetime.fromisoformat(event.start.date_time).replace(tzinfo=JST),
                    "end": datetime.fromisoformat(event.end.date_time).replace(tzinfo=JST),
                }
            )
    return events


async def get_next_day_events(target_date: date) -> list[dict]:
    """指定日 (JST) の予定を取得して時刻順のリストで返す.

    Returns:
        [{"subject": str, "start": datetime, "end": datetime}, ...]
    """
    client = _build_client()
    user_id = os.environ["AZURE_USER_ID"]

    start_of_day = datetime.combine(target_date, datetime.min.time(), tzinfo=JST)
    end_of_day = start_of_day.replace(hour=23, minute=59, second=59)

    start_iso = start_of_day.strftime("%Y-%m-%dT%H:%M:%S")
    end_iso = end_of_day.strftime("%Y-%m-%dT%H:%M:%S")

    last_exc: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            events = await _fetch_events(client, user_id, start_iso, end_iso)
            events.sort(key=lambda e: e["start"])
            return events
        except APIError as exc:
            last_exc = exc
            if exc.response_status_code == 401:
                raise RuntimeError(_GRAPH_AUTH_HINT) from exc
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(2**attempt)
        except Exception as exc:
            last_exc = exc
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(2**attempt)

    raise RuntimeError(f"Graph API call failed after {MAX_RETRIES} retries") from last_exc
