import asyncio
import logging
import re
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

from app.browser.extractor import CrashlyticsExtractor
from app.browser.session import FirebaseBrowser
from app.config import (
    Settings,
    get_project_console_urls,
    load_projects,
    project_sources,
    resolve_crashlytics_backend,
)
from app.crashlytics import APP_ID, CrashlyticsClient
from app.firebase_cli import FirebaseCliAuthError, FirebaseCliClient, FirebaseCliError
from app.db.database import SessionLocal, init_db
from app.db.repository import (
    save_crash_detail,
    save_or_update_issue,
    sync_projects,
    update_project_sync_time,
)

logger = logging.getLogger(__name__)


def _browser_source_scope(url: str) -> tuple[str | None, str]:
    parsed = urlsplit(url)
    path = unquote(parsed.path).rstrip("/")
    for component in path.split("/"):
        if APP_ID.fullmatch(component):
            return component, component
    # Route variants not exposing provider app ID remain distinct and explicitly unverified.
    identity = f"{parsed.netloc.lower()}{path}"
    return None, "console:" + sha256(identity.encode()).hexdigest()


async def sync_crashlytics(
    project_key: Optional[str] = None,
    fetch_details_limit: int = 5,
    headless: bool = True,
    projects_file: str | None = None,
    *,
    project_keys: set[str] | None = None,
) -> dict:
    """Sync Firebase crashes into the local database."""
    init_db()
    settings = Settings()
    all_projects = load_projects(projects_file)

    if project_key:
        projects = [p for p in all_projects if p["key"] == project_key]
    else:
        projects = all_projects

    if project_keys is not None:
        projects = [p for p in projects if p["key"] in project_keys]
    projects = [p for p in projects if any(
        s.get("type", "").lower() == "crashlytics" for s in project_sources(p)
    )]
    if not projects:
        print("No enabled projects found to sync.")
        return {"synced_projects": 0, "total_issues_found": 0, "details_extracted": 0, "errors": []}

    db = SessionLocal()
    try:
        sync_projects(db, all_projects)
    finally:
        db.close()

    results = {
        "synced_projects": 0,
        "total_issues_found": 0,
        "details_extracted": 0,
        "errors": [],
    }

    grouped: dict[str, list[dict]] = {"firebase_cli": [], "api": [], "browser": []}
    for project in projects:
        backend = resolve_crashlytics_backend(project, settings)
        if (backend != "browser" and not project.get("firebase_project_id")
                and not project.get("firebase_app_ids") and not get_project_console_urls(project)):
            results["errors"].append({"project": project["key"], "error": "Missing Firebase source configuration."})
            continue
        grouped[backend].append(project)

    def _merge(part: dict) -> None:
        results["synced_projects"] += part.get("synced_projects", 0)
        results["total_issues_found"] += part.get("total_issues_found", 0)
        results["details_extracted"] += part.get("details_extracted", 0)
        results["errors"].extend(part.get("errors", []))

    if grouped["firebase_cli"]:
        _merge(await asyncio.to_thread(_sync_firebase_cli, grouped["firebase_cli"], fetch_details_limit))

    if grouped["api"]:
        _merge(await asyncio.to_thread(_sync_api, grouped["api"], fetch_details_limit))

    if not grouped["browser"]:
        return results

    browser_projects = grouped["browser"]
    browser = FirebaseBrowser(settings.browser_profile, headless=headless)
    try:
        page = await browser.start()
    except Exception as exc:
        results["errors"].extend({"project": p["key"], "error": str(exc)} for p in browser_projects)
        return results
    extractor = CrashlyticsExtractor(page)

    try:
        for project in browser_projects:
            p_key = project["key"]
            try:
                p_id = project["firebase_project_id"]
                target_urls = get_project_console_urls(project)
                if not target_urls:
                    raise ValueError("Missing Firebase Console URL.")
                seen_urls: set[str] = set()
                for platform, url in target_urls:
                    if url in seen_urls:
                        print(f"\nSkipping '{p_key}' ({platform}): duplicate console_url within this project.")
                        continue
                    seen_urls.add(url)

                    print(f"\n==========================================")
                    print(f"Syncing Project: {project['name']} [{p_id}] ({p_key} / {platform})")
                    print(f"URL: {url}")
                    print(f"==========================================")

                    await page.goto(url, wait_until="domcontentloaded")
                    await page.wait_for_timeout(4000)

                    if await extractor.is_login_required():
                        msg = (
                            f"Google account login required for project '{p_key}'. "
                            "Please run: 'python -m app.main browser-check' to complete login manually."
                        )
                        print(f"ERROR: {msg}")
                        results["errors"].append({"project": p_key, "error": msg})
                        continue

                    ready = await extractor.wait_for_crashlytics_ready(timeout_ms=25000)
                    if not ready:
                        raise RuntimeError("Crashlytics dashboard did not become ready; previous results retained.")

                    list_page_url = page.url
                    app_id, source_scope = _browser_source_scope(list_page_url)
                    snap_dir = Path("data/snapshots")
                    snap_dir.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    shot_file = snap_dir / f"sync-{p_key}-{platform}-{stamp}.png"
                    await page.screenshot(path=str(shot_file), full_page=True)
                    print(f"Snapshot saved: {shot_file}")

                    # Extract list of issues from visible table rows
                    issues = await extractor.extract_issues_list(
                        project_key=p_key,
                        firebase_project_id=p_id,
                        platform=platform,
                    )
                    print(f"Found {len(issues)} issues on page.")
                    results["total_issues_found"] += len(issues)

                    # Click into top N rows to resolve real Firebase issue IDs, URLs, and full stack traces
                    detail_count = min(len(issues), max(fetch_details_limit, 0))
                    inspected = 0
                    for idx in range(detail_count):
                        issue = issues[idx]
                        print(f"  [{idx + 1}/{detail_count}] Inspecting issue: {issue.title[:60]} ({issue.events_count} events)...")

                        # Ensure we are on the issues table page and rows are ready
                        if idx > 0:
                            await page.goto(list_page_url, wait_until="domcontentloaded")
                            await extractor.wait_for_crashlytics_ready(timeout_ms=20000)

                        rows = await extractor.get_issue_row_locators()
                        if idx >= len(rows):
                            print(f"  Warning: Row index {idx} no longer available.")
                            break

                        inspected = idx + 1
                        row = rows[idx]
                        observed = await extractor.parse_issue_row(row, p_key, p_id, platform, list_page_url)
                        if observed.issue_id != issue.issue_id:
                            # The list can reorder on reload. Keep the aggregate, not someone else's detail.
                            with SessionLocal() as db:
                                save_or_update_issue(db, issue, firebase_app_id=app_id, source_scope=source_scope)
                            continue
                        await row.click()
                        # Wait for URL to navigate to /issues/<id>
                        try:
                            await page.wait_for_url("**/issues/**", timeout=15000)
                        except Exception:
                            pass
                        await page.wait_for_timeout(4000)

                        # Resolve real Firebase issue_id and URL
                        m = re.search(r"/issues/([a-zA-Z0-9_-]+)(?:/|$)", urlsplit(page.url).path)
                        detail_app_id, _ = _browser_source_scope(page.url)
                        if (not m or (app_id and detail_app_id and detail_app_id != app_id) or
                                (not issue.issue_id.startswith("row_") and issue.issue_id != m.group(1))):
                            with SessionLocal() as db:
                                save_or_update_issue(db, issue, firebase_app_id=app_id, source_scope=source_scope)
                            logger.warning("Skipped mismatched Crashlytics detail for %s", p_key)
                            continue
                        issue.issue_id = m.group(1)
                        issue.issue_url = page.url
                        detail = await extractor.extract_issue_detail(issue.issue_id)

                        db = SessionLocal()
                        try:
                            save_or_update_issue(db, issue, firebase_app_id=app_id, source_scope=source_scope)
                            save_crash_detail(db, p_key, detail, source_scope=source_scope)
                            results["details_extracted"] += 1
                        finally:
                            db.close()

                    # Save remaining issues beyond detail limit
                    if len(issues) > inspected:
                        db = SessionLocal()
                        try:
                            for issue in issues[inspected:]:
                                save_or_update_issue(db, issue, firebase_app_id=app_id, source_scope=source_scope)
                        finally:
                            db.close()

                if any(err["project"] == p_key for err in results["errors"]):
                    continue
                db = SessionLocal()
                try:
                    update_project_sync_time(db, p_key)
                finally:
                    db.close()

                results["synced_projects"] += 1
            except Exception as exc:
                results["errors"].append({"project": p_key, "error": str(exc)})
                logger.exception("Firebase sync failed for %s", p_key)

    finally:
        await browser.close()

    return results


def _sync_api(projects: list[dict], fetch_details_limit: int) -> dict:
    from google.auth.exceptions import DefaultCredentialsError, RefreshError

    results = {"synced_projects": 0, "total_issues_found": 0, "details_extracted": 0, "errors": []}
    projects = [
        project for project in projects
        if project.get("firebase_project_id") or project.get("firebase_app_ids")
        or get_project_console_urls(project)
    ]
    if not projects:
        return results

    try:
        session = CrashlyticsClient.authorize()
    except DefaultCredentialsError:
        results["errors"] = [
            {"project": project["key"], "error": "Google login required. Run ./run.sh login."}
            for project in projects
        ]
        return results

    with session:
        client = CrashlyticsClient(session)
        for project in projects:
            project_key = project["key"]
            try:
                if not project.get("firebase_project_id"):
                    raise ValueError("Missing firebase_project_id in the project configuration.")
                app_ids = client.app_ids(project)
                project_failed = False
                with SessionLocal() as db:
                    for app_id in app_ids:
                        try:
                            issues = list(client.issues(project, app_id))
                            results["total_issues_found"] += len(issues)
                            for issue in issues:
                                save_or_update_issue(db, issue, firebase_app_id=app_id)
                            for issue in issues[:max(fetch_details_limit, 0)]:
                                detail = client.detail(app_id, issue.issue_id)
                                if detail is not None:
                                    save_crash_detail(db, project_key, detail, source_scope=app_id)
                                    results["details_extracted"] += 1
                        except RefreshError:
                            raise
                        except Exception as exc:
                            db.rollback()
                            project_failed = True
                            results["errors"].append({"project": project_key, "error": str(exc)})
                            logger.exception("Crashlytics sync failed for %s / %s", project_key, app_id)
                    if not project_failed:
                        update_project_sync_time(db, project_key)
                        results["synced_projects"] += 1
            except RefreshError:
                results["errors"].append({
                    "project": project_key,
                    "error": "Google login required. Run ./run.sh login.",
                })
            except Exception as exc:
                results["errors"].append({"project": project_key, "error": str(exc)})
                logger.exception("Crashlytics sync failed for %s", project_key)
    return results


def _sync_firebase_cli(projects: list[dict], fetch_details_limit: int) -> dict:
    results = {"synced_projects": 0, "total_issues_found": 0, "details_extracted": 0, "errors": []}
    projects = [
        project for project in projects
        if project.get("firebase_project_id") or project.get("firebase_app_ids")
        or get_project_console_urls(project)
    ]
    if not projects:
        return results

    try:
        client = FirebaseCliClient()
        client.start()
    except FirebaseCliError as exc:
        results["errors"] = [{"project": project["key"], "error": str(exc)} for project in projects]
        return results

    try:
        for project in projects:
            project_key = project["key"]
            try:
                if not project.get("firebase_project_id"):
                    raise ValueError("Missing firebase_project_id in the project configuration.")
                app_ids = client.app_ids(project)
                project_failed = False
                with SessionLocal() as db:
                    for app_id in app_ids:
                        try:
                            issues = list(client.issues(project, app_id))
                            results["total_issues_found"] += len(issues)
                            for issue in issues:
                                save_or_update_issue(db, issue, firebase_app_id=app_id)
                            for issue in issues[:max(fetch_details_limit, 0)]:
                                detail = client.detail(app_id, issue.issue_id)
                                if detail is not None:
                                    save_crash_detail(db, project_key, detail, source_scope=app_id)
                                    results["details_extracted"] += 1
                        except FirebaseCliAuthError:
                            raise
                        except Exception as exc:
                            db.rollback()
                            project_failed = True
                            results["errors"].append({"project": project_key, "error": str(exc)})
                            logger.exception(
                                "Firebase CLI Crashlytics sync failed for %s / %s", project_key, app_id
                            )
                    if not project_failed:
                        update_project_sync_time(db, project_key)
                        results["synced_projects"] += 1
            except FirebaseCliAuthError as exc:
                results["errors"].append({"project": project_key, "error": str(exc)})
            except Exception as exc:
                results["errors"].append({"project": project_key, "error": str(exc)})
                logger.exception("Firebase CLI Crashlytics sync failed for %s", project_key)
    finally:
        client.close()
    return results


def run_sync(project_key: Optional[str] = None, headless: bool = True, fetch_details_limit: int = 5):
    return asyncio.run(
        sync_crashlytics(
            project_key=project_key,
            headless=headless,
            fetch_details_limit=fetch_details_limit,
        )
    )
