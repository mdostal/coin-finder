import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for

import run_pipeline
from web.bound_targets import add_target, list_mounted_volumes, list_targets, remove_target
from web.mounts import get_mount_settings, install_rclone, is_mounted, is_rclone_installed, list_mounts, list_remotes, mount, remote_status, remove_remote, save_mount_settings, test_mount, unmount
from tools.check_fork_coins import check_fork_coins_for_addresses, render_fork_coin_report
from tools.check_wallet_balances import check_wallet_balances, load_service, _check_balance_with_retries
from tools.checkpoint_store import clear_pause_for, request_pause_for
from config.wallet import WALLET_SERVICES
from tools.crawl_transaction_graph import crawl_wallet_cluster, load_seed_addresses, render_cluster_report
from tools.detect_hidden_volumes import render_hidden_volumes_report, scan_for_hidden_volumes
from tools.find_password_candidates import find_candidate_lines, scan_directory as scan_directory_for_password_candidates
from tools.find_seed_phrases import find_candidate_phrases, scan_directory
from tools.match_seed_phrases import load_phrases_from_file, match_phrases, render_match_report
from tools.scan_google_drive import get_drive_service, scan_drive_for_wallets
from tools.scan_gmail import (
    DEFAULT_QUERIES as DEFAULT_GMAIL_QUERIES,
    bind_gmail_account,
    is_gmail_bound,
    scan_gmail_for_wallet_clues,
    unbind_gmail_account,
)
from tools.scan_wallet_dat import check_addresses_balances, scan_wallet_for_addresses
from tools.extract_private_key import extract_wif_for_address
from web.findings import archive, archive_all_zero_balance, clear_all_findings, list_findings, record_finding, set_watched, unarchive
from tools.unlock_exodus_wallet import run_exodus_unlock
from tools.unlock_wallet import check_network_status, run_unlock
from web.jobs import consume_job_result, create_job, get_job, list_jobs, report_progress, run_job, running_jobs_count, start_job
from web.native_dialogs import pick_path
from web.paths import app_data_dir, is_frozen
from web.update import check_for_update, perform_update
from web.vault import add_vault_entry, edit_vault_entry, list_vault_entries, resolve_vault_entries_with_values, revoke_vault_entry
from web.rclone_wizard import DEFAULT_SCOPE, SCOPE_CHOICES, create_remote, update_remote_credentials
from web.crawl_runs import clear_all_crawl_runs, compute_confidence_scores, find_overlap_addresses, get_cross_group_overlap, get_runs_graph_data, list_crawl_runs, record_crawl_run
from web.scan_history import clear_scan_history, list_scan_history, record_scan
from web.auto_unlock_history import (
    clear_auto_unlock_history,
    latest_status_by_wallet_path,
    list_auto_unlock_history,
    record_auto_unlock_run,
)
from web.credential_scan_cache import credential_status_index, mark_address_extracted, run_credential_scan
from web.scan_excludes import add_exclude, list_excludes, remove_exclude
from web.staging_index import (
    DEFAULT_DB_PATH as STAGING_INDEX_DB_PATH,
    get_staged_entry,
    list_staged_entries,
    set_staged_decision,
    stage_and_index,
)
from web.scan_settings import (
    get_auto_profile,
    get_settings,
    resolve_analyze_processes,
    resolve_check_balances_workers,
    resolve_search_walk_threads,
    set_mode,
    set_overrides,
)
from tools.scan_index import DEFAULT_DB_PATH as SCAN_INDEX_DB_PATH, clear_scan_index, count_scanned_files
from web import ai_assist

REPO_ROOT = Path(__file__).resolve().parent.parent
# Unchanged (REPO_ROOT/ui_output) for a source install -- only a frozen
# desktop build's output moves to the persistent app-data dir, since only
# that case has the "gets wiped on every reinstall" problem app_data_dir()
# exists to fix.
DEFAULT_OUTPUT_ROOT = (app_data_dir() if is_frozen() else REPO_ROOT) / "ui_output"
DEFAULT_STAGING_DIR = DEFAULT_OUTPUT_ROOT / "staged"
ALLOWED_HOSTS = ("127.0.0.1", "localhost")


def create_app(host="127.0.0.1"):
    """
    Flask app factory. Refuses to construct an app bound to anything but
    127.0.0.1/localhost -- this app handles local wallet files and
    (transiently, for unlock flows) real password/seed candidates, and must
    never be reachable beyond this machine. Enforced here, not left to
    whatever `app.run(host=...)` is called with later.
    """
    if host not in ALLOWED_HOSTS:
        raise RuntimeError(
            f"Refusing to create app bound to host={host!r}. This app handles local "
            "wallet files and unlock candidates -- it must only bind to "
            f"{'/'.join(ALLOWED_HOSTS)}."
        )

    app = Flask(__name__)
    app.jinja_env.filters["timestamp_to_local"] = lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))

    # Werkzeug's default MAX_FORM_PARTS (1000) and MAX_FORM_MEMORY_SIZE
    # (500KB) exist to protect a *public* server from a form-flooding DoS.
    # This app only ever binds to 127.0.0.1 (enforced above) and talks to
    # itself -- that threat model doesn't apply. Hit the 1000-part default
    # for real at a real scale (a bulk action over thousands of findings)
    # even after deduplicating to distinct wallet files client-side; raised
    # well past any realistic selection size here rather than the request
    # silently failing with "Request Entity Too Large" again as this
    # project's data grows.
    app.config["MAX_FORM_PARTS"] = 200_000
    app.config["MAX_FORM_MEMORY_SIZE"] = 64 * 1024 * 1024

    @app.context_processor
    def inject_running_jobs_count():
        # Powers the always-visible "N running" header chip on every page
        # (base.html) -- the fix for a background job looking "cancelled"
        # just because you navigated away from its own status page.
        return {"running_jobs_count": running_jobs_count()}

    @app.context_processor
    def inject_active_nav_group():
        # Which of the 4 top-level nav groups (base.html) the current page
        # belongs to, so its group link and in-page tab strip can render
        # active -- purely presentational, computed from the endpoint so
        # no route needs to pass this explicitly.
        return {"active_nav_group": _NAV_GROUP_BY_ENDPOINT.get(request.endpoint), "nav_groups": _NAV_GROUPS}

    @app.errorhandler(404)
    def unavailable(error):
        if request.path.startswith(("/api/", "/static/")):
            return error
        return render_template("unavailable.html"), 404

    @app.route("/healthz")
    def healthz():
        """
        Deliberately cheap liveness check -- zero I/O, not a repurposing of
        `/` (which loads targets/volumes/findings). Exists so the desktop
        app shell (src-tauri/) can cheaply poll "is the sidecar up yet"
        without that poll itself being slow.
        """
        return jsonify({"status": "ok"})

    @app.route("/api/status")
    def api_status():
        status = check_network_status()
        return jsonify(
            {
                "network_status": status,
                "features": {
                    "unlock": "requires OFFLINE -- refuses to run otherwise" if status != "OFFLINE" else "available",
                    "scan": "local discovery works offline. Balance checks need network access.",
                    "drive_scan": "available (needs network for Google's API)" if status != "OFFLINE" else "unavailable while offline",
                },
            }
        )

    @app.route("/api/scan-settings", methods=["GET"])
    def api_get_scan_settings():
        """
        Read/write contract for the resource-control settings
        (structured-outline.md #1.6). All four fields are now consumed by
        a job dispatch route (sse-06 generalized sse-02's check_balances-
        only wiring) -- see _run_find_job for search_walk_threads/
        analyze_processes, and _run_check_balances_job/
        _run_check_balances_selected_job for the original two.

        The "auto" key is additional, UI-only data -- get_settings()
        itself (mode + overrides, the persisted shape) is unchanged, so
        it always round-trips byte-for-byte through a POST. "auto" is the
        live-computed, read-only "what auto mode would use on this exact
        machine right now" for all four fields, recomputed on every GET
        (never cached) -- see get_auto_profile()'s own docstring for why
        that matters.
        """
        return jsonify({**get_settings(), "auto": get_auto_profile()})

    @app.route("/api/scan-settings", methods=["POST"])
    def api_set_scan_settings():
        data = request.get_json(silent=True) or {}
        try:
            if "mode" in data:
                set_mode(data["mode"])
            if "overrides" in data:
                set_overrides(data["overrides"])
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return api_get_scan_settings()

    @app.route("/")
    def index():
        return render_template("index.html", error=request.args.get("error"), **_index_context())

    @app.route("/scan-index/clear", methods=["POST"])
    def scan_index_clear():
        clear_scan_index()
        return redirect(url_for("index"))

    @app.route("/api/browse")
    def browse():
        raw_path = request.args.get("path") or str(Path.home())
        try:
            target = Path(raw_path).expanduser().resolve()
        except (OSError, RuntimeError) as e:
            return jsonify({"error": f"Could not resolve path: {e}"}), 400

        if not target.exists() or not target.is_dir():
            return jsonify({"error": f"Not a directory: {target}"}), 400

        try:
            subdirectories = sorted(
                str(child) for child in target.iterdir() if child.is_dir() and not child.is_symlink()
            )
        except OSError as e:
            return jsonify({"error": f"Could not list directory: {e}"}), 400

        return jsonify({"path": str(target), "subdirectories": subdirectories})

    @app.route("/api/pick-path", methods=["POST"])
    def api_pick_path():
        mode = request.form.get("mode") or "file"
        try:
            path = pick_path(mode=mode)
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"path": path})

    def _running_find_job_for(target):
        # Guards against a real bug hit live: nothing stopped the same
        # directory (most often a slow cloud-mounted drive) from getting
        # scanned by two concurrent `find` jobs at once -- e.g. clicking
        # "Resume" on the interrupted-scan banner twice, or a stray extra
        # click right after an app restart. Both jobs are individually
        # harmless (record_finding() is an upsert), but they double real
        # API/CPU load against the same source for no benefit. Redirects
        # to the existing job instead of starting a duplicate.
        for job in list_jobs():
            if job.get("kind") == "find" and job.get("label") == target and job.get("status") == "running":
                return job["job_id"]
        return None

    def _running_check_balances_job_for(output_dir):
        # Mirrors _running_find_job_for immediately above, for the same
        # class of bug one stage later: nothing stopped two check-balances
        # jobs from racing against the same output_dir, last-writer-wins
        # clobbering the same checkpoint file and checks/wallet_balances.json.
        # Matched on the checkpoint path itself, not job["label"] --
        # unlike a `find` job's label (always == its target directory), a
        # check-balances job's label varies by dispatch route (the
        # original scan's input_dir from scan_check_balances, vs. the
        # output_dir itself from scans_view_check_balances) and isn't a
        # reliable proxy for "same output_dir" -- checkpoint_path (derived
        # straight from output_dir by _balance_checkpoint_path) is the
        # actual shared resource this guard exists to protect, so it's
        # what gets compared. Only ever set for the two "whole scan"
        # check-balances routes (scan_check_balances/
        # scans_view_check_balances) -- the check-balances-selected
        # variant writes to its own isolated output_dir/selections/<job_id>/
        # and never sets checkpoint_path at all, so it can never collide
        # here and isn't guarded.
        target_checkpoint_path = _balance_checkpoint_path(output_dir)
        for job in list_jobs():
            if job.get("kind") == "check-balances" and job.get("checkpoint_path") == target_checkpoint_path and job.get("status") == "running":
                return job["job_id"]
        return None

    def _running_test_mount_job_for(remote_name):
        # Mirrors _running_find_job_for/_running_check_balances_job_for
        # immediately above, for the same class of bug: a test-mount
        # could itself trip the same rate limiting it exists to detect if
        # two ran concurrently against the same remote (see
        # test_mount()'s docstring in web/mounts.py). Refuses a second
        # concurrent test instead of racing.
        for job in list_jobs():
            if job.get("kind") == "test-mount" and job.get("label") == remote_name and job.get("status") == "running":
                return job["job_id"]
        return None

    @app.route("/scan", methods=["POST"])
    def start_scan():
        input_dir = (request.form.get("input_dir") or "").strip()
        if not input_dir or not Path(input_dir).is_dir():
            return render_template(
                "index.html",
                error="Choose an existing folder or reconnect the drive and try again.",
                attempted_dir=input_dir,
                **_index_context(),
            ), 400

        existing_job_id = _running_find_job_for(input_dir)
        if existing_job_id:
            return redirect(url_for("scan_status", job_id=existing_job_id))

        # A real unchecked HTML checkbox submits nothing at all -- "on by
        # default" is achieved in index.html by rendering the checkbox
        # pre-checked (main scan form) or as a hidden field fixed to "1"
        # (the per-target quick-scan buttons, which show no checkbox at
        # all), not by treating an absent field as "on" here.
        index_db_path = SCAN_INDEX_DB_PATH if request.form.get("dedup_index") else None

        # Stage 1 only (search + analyze) -- fast, no network calls. See
        # scan_check_balances() for the slow stage, kicked off separately
        # once you've seen what stage 1 actually found.
        output_dir = str(DEFAULT_OUTPUT_ROOT / Path(input_dir).name)
        job_id = create_job(kind="find", label=input_dir, checkpoint_path=_find_checkpoint_path(output_dir))
        start_job(job_id, _run_find_job, input_dir, job_id, index_db_path)
        return redirect(url_for("scan_status", job_id=job_id))

    @app.route("/scan/mounts", methods=["POST"])
    def start_scan_mounts():
        """
        Scan one or more currently-mounted drives at once instead of
        picking them one at a time -- each selected mount point becomes
        its own find job. web/jobs.py already runs every job in its own
        background thread, so selecting several here already runs them
        genuinely concurrently; no extra "decide parallel vs sequential"
        logic is needed on top of that.
        """
        mount_points = [p for p in request.form.getlist("mount_points") if p]
        if not mount_points:
            return render_template("index.html", error="Select at least one mounted drive to scan.", **_index_context()), 400

        index_db_path = SCAN_INDEX_DB_PATH if request.form.get("dedup_index") else None

        invalid = [p for p in mount_points if not Path(p).is_dir()]
        if invalid:
            return (
                render_template(
                    "index.html",
                    error=f"Not a directory (unmounted since this page loaded?): {invalid[0]}",
                    **_index_context(),
                ),
                400,
            )

        for mount_point in mount_points:
            if _running_find_job_for(mount_point):
                continue
            output_dir = str(DEFAULT_OUTPUT_ROOT / Path(mount_point).name)
            job_id = create_job(kind="find", label=mount_point, checkpoint_path=_find_checkpoint_path(output_dir))
            start_job(job_id, _run_find_job, mount_point, job_id, index_db_path)

        return redirect(url_for("jobs_page"))

    @app.route("/scan/<job_id>")
    def scan_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("scan.html", job_id=job_id, job=job)

    @app.route("/scan/<job_id>/check-balances", methods=["POST"])
    def scan_check_balances(job_id):
        job = get_job(job_id)
        if job is None or job.get("kind") != "find" or job["status"] != "done":
            abort(404)

        output_dir = job["result"]["output_dir"]
        existing_balances_job_id = _running_check_balances_job_for(output_dir)
        if existing_balances_job_id:
            return redirect(url_for("scan_balances_status", job_id=existing_balances_job_id))

        balances_job_id = create_job(kind="check-balances", label=job["label"], checkpoint_path=_balance_checkpoint_path(output_dir))
        start_job(balances_job_id, _run_check_balances_job, output_dir, balances_job_id, job["label"])
        return redirect(url_for("scan_balances_status", job_id=balances_job_id))

    @app.route("/scan/<job_id>/check-balances-selected", methods=["POST"])
    def scan_check_balances_selected(job_id):
        job = get_job(job_id)
        if job is None or job.get("kind") != "find" or job["status"] != "done":
            abort(404)

        selected_files = request.form.getlist("files")
        if not selected_files:
            return render_template("scan.html", job_id=job_id, job=job, error="Select at least one file first."), 400

        output_dir = job["result"]["output_dir"]
        balances_job_id = create_job(kind="check-balances", label=f"{len(selected_files)} selected file(s)")
        start_job(balances_job_id, _run_check_balances_selected_job, output_dir, selected_files, balances_job_id, job["label"])
        return redirect(url_for("scan_balances_status", job_id=balances_job_id))

    @app.route("/scans")
    def scans_page():
        return render_template("scans.html", scans=list_scan_history())

    @app.route("/scans/clear", methods=["POST"])
    def scans_clear():
        clear_scan_history()
        return redirect(url_for("scans_page"))

    @app.route("/scans/view")
    def scan_view():
        # Durable counterpart to scan_status() -- reads find_summary.json
        # straight off disk instead of an in-memory job, so it works after
        # a restart / from a different session. output_dir doubles as
        # scan_history's own primary key, so no separate ID scheme needed.
        output_dir = (request.args.get("output_dir") or "").strip()
        result = _read_json(Path(output_dir) / "find_summary.json") if output_dir else None
        if result is None:
            abort(404)

        balances = _load_scan_results(output_dir)
        return render_template("scan.html", job=None, job_id=None, output_dir=output_dir, result=result, balances=balances, error=None)

    @app.route("/scans/view/check-balances", methods=["POST"])
    def scans_view_check_balances():
        output_dir = (request.form.get("output_dir") or "").strip()
        if not output_dir or not Path(output_dir).is_dir():
            abort(404)

        existing_balances_job_id = _running_check_balances_job_for(output_dir)
        if existing_balances_job_id:
            return redirect(url_for("scan_balances_status", job_id=existing_balances_job_id))

        balances_job_id = create_job(kind="check-balances", label=output_dir, checkpoint_path=_balance_checkpoint_path(output_dir))
        start_job(balances_job_id, _run_check_balances_job, output_dir, balances_job_id)
        return redirect(url_for("scan_balances_status", job_id=balances_job_id))

    @app.route("/scans/view/check-balances-selected", methods=["POST"])
    def scans_view_check_balances_selected():
        output_dir = (request.form.get("output_dir") or "").strip()
        if not output_dir or not Path(output_dir).is_dir():
            abort(404)

        selected_files = request.form.getlist("files")
        if not selected_files:
            result = _read_json(Path(output_dir) / "find_summary.json")
            balances = _load_scan_results(output_dir)
            return (
                render_template(
                    "scan.html", job=None, job_id=None, output_dir=output_dir, result=result, balances=balances, error="Select at least one file first."
                ),
                400,
            )

        balances_job_id = create_job(kind="check-balances", label=f"{len(selected_files)} selected file(s)")
        start_job(balances_job_id, _run_check_balances_selected_job, output_dir, selected_files, balances_job_id)
        return redirect(url_for("scan_balances_status", job_id=balances_job_id))

    @app.route("/scan/balances/<job_id>")
    def scan_balances_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)

        results = None
        if job["status"] == "done":
            results = _load_scan_results(job["result"]["output_dir"])

        return render_template("scan_balances.html", job_id=job_id, job=job, results=results)

    @app.route("/api/jobs/<job_id>")
    def job_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return jsonify(job)

    @app.route("/item/scan-wallet-dat", methods=["POST"])
    def item_scan_wallet_dat():
        wallet_path = (request.form.get("wallet_path") or "").strip()
        if not wallet_path or not Path(wallet_path).is_file():
            return render_template("index.html", error=f"Not a file: {wallet_path}"), 400

        job_id = create_job(kind="scan-wallet-dat", label=wallet_path)
        start_job(job_id, _run_scan_wallet_dat_job, wallet_path, job_id)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/item/crawl", methods=["POST"])
    def item_crawl():
        addresses = _split_lines(request.form.get("addresses"))
        if not addresses:
            return render_template("index.html", error="Enter at least one address."), 400

        generations = _clamp_generations(request.form.get("generations"))
        job_id = create_job(kind="crawl", label=f"{len(addresses)} address(es)")
        start_job(job_id, _run_crawl_job, addresses, generations, job_id)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/item/fork-coins", methods=["POST"])
    def item_fork_coins():
        addresses = _split_lines(request.form.get("addresses"))
        if not addresses:
            return render_template("index.html", error="Enter at least one address."), 400

        job_id = run_job(_run_fork_coins_job, addresses, kind="fork-coins", label=f"{len(addresses)} address(es)")
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/lookup")
    def lookup_form():
        return render_template("lookup.html", coins=sorted(WALLET_SERVICES.keys()), error=None)

    @app.route("/lookup", methods=["POST"])
    def lookup_submit():
        coin = (request.form.get("coin") or "").strip()
        address = (request.form.get("address") or "").strip()
        if not coin or not address:
            return render_template("lookup.html", coins=sorted(WALLET_SERVICES.keys()), error="Enter both a coin and an address."), 400

        job_id = run_job(_run_quick_lookup_job, coin, address, kind="quick-lookup", label=f"{coin}: {address}")
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/item/find-seed-phrases", methods=["POST"])
    def item_find_seed_phrases():
        target_path = (request.form.get("target_path") or "").strip()
        if not target_path or not Path(target_path).exists():
            return render_template("index.html", error=f"Not found: {target_path}"), 400

        job_id = run_job(_run_find_seed_phrases_job, target_path, kind="find-seed-phrases", label=target_path)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/item/match-seed-phrases", methods=["POST"])
    def item_match_seed_phrases():
        phrases_file = (request.form.get("phrases_file") or "").strip()
        if not phrases_file or not Path(phrases_file).is_file():
            return render_template("index.html", error=f"Not a file: {phrases_file}"), 400

        job_id = run_job(_run_match_seed_phrases_job, phrases_file, kind="match-seed-phrases", label=phrases_file)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/item/find-password-candidates", methods=["POST"])
    def item_find_password_candidates():
        target_path = (request.form.get("target_path") or "").strip()
        if not target_path or not Path(target_path).exists():
            return render_template("index.html", error=f"Not found: {target_path}"), 400

        job_id = run_job(_run_find_password_candidates_job, target_path, kind="find-password-candidates", label=target_path)
        return redirect(url_for("password_scan_review", job_id=job_id))

    @app.route("/password-scan/<job_id>")
    def password_scan_review(job_id):
        """
        Review-only page for find-password-candidates results: which file,
        which line, what matched -- see password_scan_review.html. Nothing
        here ingests anything into the vault; that is a separate follow-up
        story (pns-02). Reuses get_job() (not consume_job_result()) since,
        unlike an unlock/extract-key result, this job's result is not
        secret/once-only -- it's a reviewable candidate list a human may
        need to look at more than once (and, in the follow-up story, select
        from) before anything happens with it.
        """
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("password_scan_review.html", job_id=job_id, job=job)

    @app.route("/password-scan/<job_id>/confirm", methods=["POST"])
    def password_scan_confirm(job_id):
        """
        pns-02: the one and only place a password-scan candidate can reach
        the vault -- an explicit, human-confirmed selection, never a bulk
        "add everything found" (see password_scan_review() above and
        tools/find_password_candidates.py's module docstring for why this
        scanner's output is only ever "candidates", reviewed by a human,
        not auto-trusted findings).

        Selected candidates arrive as "candidate" form values that are
        integer indexes into _flatten_password_candidates(job.result
        ["candidates"]) -- the exact same flat, ordered list
        password_scan_review.html numbers its checkboxes from -- rather
        than raw file/line/value text posted back from the client. That
        way an index always resolves to the exact candidate the job
        actually produced server-side; nothing about which candidate gets
        ingested is trusted from client-supplied content.

        Mirrors vault_add()'s existing temp-file-write-then-delete-in-a-
        finally-block pattern exactly, once per selected candidate (add_
        vault_entry takes one name/value pair per call -- there is no bulk
        ingestion path).
        """
        job = get_job(job_id)
        if job is None:
            abort(404)

        candidates_by_file = ((job.get("result") or {}).get("candidates")) or {}
        flat_candidates = _flatten_password_candidates(candidates_by_file)

        selected_indexes = set()
        for raw_index in request.form.getlist("candidate"):
            try:
                index = int(raw_index)
            except ValueError:
                continue
            if 0 <= index < len(flat_candidates):
                selected_indexes.add(index)

        if not selected_indexes:
            return (
                render_template(
                    "password_scan_review.html",
                    job_id=job_id,
                    job=job,
                    error="Select at least one candidate before adding to the vault -- nothing was added.",
                ),
                400,
            )

        added_names = []
        for index in sorted(selected_indexes):
            file_path, candidate = flat_candidates[index]
            name = f"note-scan-{_password_scan_candidate_hash(file_path, candidate)[:12]}"
            description = (
                f"Password-scan candidate from {file_path}:{candidate['line_number']} "
                f"({candidate['match_type']} -- {candidate['detail']})"
            )

            # Same write-to-temp-file-then-delete-in-a-finally-block
            # discipline as vault_add() above -- the raw value never
            # travels as a CLI argument, and the temp file never
            # outlives this single add_vault_entry() call.
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
                f.write(candidate["matched_value"])
                value_path = f.name

            try:
                add_vault_entry(name, value_path, description=description)
            finally:
                Path(value_path).unlink(missing_ok=True)

            added_names.append(name)

        return render_template("password_scan_review.html", job_id=job_id, job=job, added=added_names)

    @app.route("/item-result/<job_id>")
    def item_result(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("item_result.html", job_id=job_id, job=job)

    @app.route("/item/unlock", methods=["GET"])
    def item_unlock_form():
        return render_template("unlock.html", network_status=check_network_status(), vault_entries=list_vault_entries(), error=None)

    @app.route("/item/unlock", methods=["POST"])
    def item_unlock():
        # Re-checked here, at the moment of the actual request -- never
        # trusted from the GET page load or from anything the client sent.
        # Default behavior (checkbox unchecked) still refuses when online --
        # but the user can explicitly choose to proceed anyway. This is an
        # informed-choice override, not a silent bypass: we ask, they decide.
        network_status = check_network_status()
        allow_online = request.form.get("allow_online") == "1"

        if network_status != "OFFLINE" and not allow_online:
            return (
                render_template(
                    "unlock.html",
                    network_status=network_status,
                    vault_entries=list_vault_entries(),
                    error=(
                        f"Network status is {network_status}, not OFFLINE. Testing real passwords "
                        "against a real wallet is safest with network disabled. Disconnect and try "
                        'again, or check "run anyway" below if you understand the risk and want to '
                        "proceed online."
                    ),
                ),
                409,
            )

        target_path = (request.form.get("target_path") or "").strip()
        candidates = request.form.get("candidates") or ""
        kind = request.form.get("kind") or "btcrecover"
        vault_names = request.form.getlist("vault_entries")

        if not target_path or not Path(target_path).is_file():
            return render_template("unlock.html", network_status=network_status, vault_entries=list_vault_entries(), error=f"Not a file: {target_path}"), 400
        if not candidates.strip() and not vault_names:
            return (
                render_template(
                    "unlock.html",
                    network_status=network_status,
                    vault_entries=list_vault_entries(),
                    error="Enter at least one candidate password/phrase, or select a saved vault entry to try.",
                ),
                400,
            )

        # Free-text candidates and resolved vault values are combined into
        # one local file -- never placed in the URL/query string, matching
        # the CLI tools' file-only-candidates rule. vault_pairs is kept only
        # in memory, for this job's own after-the-fact "which label matched"
        # comparison -- never written to disk.
        vault_pairs = resolve_vault_entries_with_values(vault_names) if vault_names else []
        lines = _split_lines(candidates) + [value for _, value in vault_pairs]
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("\n".join(lines))
            candidates_path = f.name

        job_fn = _run_exodus_unlock_job if kind == "exodus" else _run_btcrecover_unlock_job
        job_id = run_job(
            job_fn, target_path, candidates_path, allow_online=allow_online, vault_pairs=vault_pairs, secret=True, kind="unlock", label=target_path
        )
        return redirect(url_for("item_unlock_status", job_id=job_id))

    @app.route("/item/unlock-status/<job_id>")
    def item_unlock_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("unlock_status.html", job_id=job_id, job=job)

    @app.route("/item/unlock-result/<job_id>")
    def item_unlock_result(job_id):
        job = consume_job_result(job_id)
        if job is None:
            abort(404)
        return render_template("unlock_result.html", job_id=job_id, job=job)

    @app.route("/wordlist-crack", methods=["GET"])
    def wordlist_crack_form():
        return render_template("wordlist_crack.html", network_status=check_network_status(), error=None)

    @app.route("/wordlist-crack", methods=["POST"])
    def wordlist_crack_submit():
        # rtpc-01: same re-check-at-request-time discipline as item_unlock()
        # -- never trusted from the GET page load. Default (checkbox
        # unchecked) still refuses when online; an explicit allow_online=1
        # is an informed-choice override, not a bypass. The actual hard
        # gate is still the one inside tools/unlock_wallet.run_unlock() --
        # this is only a fast pre-check to avoid starting a job for
        # nothing.
        network_status = check_network_status()
        allow_online = request.form.get("allow_online") == "1"

        if network_status != "OFFLINE" and not allow_online:
            return (
                render_template(
                    "wordlist_crack.html",
                    network_status=network_status,
                    error=(
                        f"Network status is {network_status}, not OFFLINE. Testing real passwords "
                        "against a real wallet is safest with network disabled. Disconnect and try "
                        'again, or check "run anyway" below if you understand the risk and want to '
                        "proceed online."
                    ),
                ),
                409,
            )

        wallet_path = (request.form.get("wallet_path") or "").strip()
        if not wallet_path or not Path(wallet_path).is_file():
            return render_template("wordlist_crack.html", network_status=network_status, error=f"Not a file: {wallet_path}"), 400

        wordlist_file = request.files.get("wordlist")
        if wordlist_file is None or not wordlist_file.filename:
            return (
                render_template(
                    "wordlist_crack.html", network_status=network_status, error="Choose a wordlist file to upload (one candidate password per line)."
                ),
                400,
            )

        # Saved straight to a local temp file -- never read into memory or
        # logged by this app. _run_wordlist_crack_job below deletes it once
        # the job finishes, whether that's a match, a clean no-match, or an
        # exception (including the offline gate's own refusal) -- same
        # file-only-candidates discipline every other unlock path in this
        # app already follows for its own candidates file.
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            candidates_path = f.name
        wordlist_file.save(candidates_path)

        job_id = run_job(
            _run_wordlist_crack_job,
            wallet_path,
            candidates_path,
            allow_online=allow_online,
            wordlist_filename=wordlist_file.filename,
            secret=True,
            kind="wordlist-crack",
            label=wallet_path,
        )
        return redirect(url_for("wordlist_crack_status", job_id=job_id))

    @app.route("/wordlist-crack/status/<job_id>")
    def wordlist_crack_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("wordlist_crack_status.html", job_id=job_id, job=job)

    @app.route("/wordlist-crack/review/<job_id>")
    def wordlist_crack_review(job_id):
        job = consume_job_result(job_id)
        if job is None:
            abort(404)
        # rtpc-02: the job row (and, with it, job["started_at"]) is gone
        # after the consume_job_result() call above -- this is the only
        # moment "found at" is available, so it's captured here and
        # carried forward as a hidden form field on the review page's
        # confirm-to-vault form, not re-derived later in
        # wordlist_crack_confirm() (which has no job to look up).
        found_at = _format_job_started_at(job.get("started_at"))
        return render_template("wordlist_crack_review.html", job_id=job_id, job=job, found_at=found_at)

    @app.route("/wordlist-crack/confirm", methods=["POST"])
    def wordlist_crack_confirm():
        """
        rtpc-02: the one and only place a wordlist-crack result can reach
        the vault -- an explicit, human-confirmed "Add to vault" action,
        never a silent auto-add (see wordlist_crack_review.html's
        confirm form, only ever rendered when job.result.found is true).

        The wordlist-crack job is secret=True/once-only (see
        consume_job_result()) -- by the time this route runs, the job row
        that produced the result is already deleted from the registry.
        So, unlike password_scan_confirm (which still has a live job to
        re-read), the found password and its provenance travel forward as
        hidden form fields on the review page's own confirm form -- the
        same page that already displayed this exact value once. Nothing
        new is exposed; this route just relays what was already shown.

        Mirrors vault_add()'s/password_scan_confirm()'s existing temp-
        file-write-then-delete-in-a-finally-block pattern for the value.

        Idempotent by design, not by an extra existence check: the vault
        entry name is deterministic from job_id (see
        _wordlist_crack_vault_name()), so re-posting this same form (a
        double-click, a retried request) resolves to the exact same name
        both times -- add_vault_entry's drop-then-enable is an upsert by
        name on both backends, so a second confirm overwrites the same
        entry in place rather than creating a second one. Same precedent
        as password_scan_confirm's note-scan-{hash} naming.
        """
        job_id = (request.form.get("job_id") or "").strip()
        wallet_path = (request.form.get("wallet_path") or "").strip()
        value = request.form.get("value") or ""
        wordlist_filename = (request.form.get("wordlist_filename") or "").strip()
        found_at = (request.form.get("found_at") or "").strip()

        if not job_id or not wallet_path or not value:
            abort(400)

        name = _wordlist_crack_vault_name(job_id)
        description = f"Wordlist crack match against {wallet_path}" + (f" (wordlist: {wordlist_filename})" if wordlist_filename else "")
        tags = {
            "wordlist": wordlist_filename or "unknown",
            "method": "btcrecover-wordlist-crack",
            "found_at": found_at or "unknown",
            "wallet_path": wallet_path,
        }

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(value)
            value_path = f.name

        try:
            add_vault_entry(name, value_path, description=description, tags=tags)
        finally:
            Path(value_path).unlink(missing_ok=True)

        # Synthetic job dict for the template's reuse -- the real job row
        # is long gone (see the docstring above); this carries just enough
        # of its shape (job.result.found/wallet_path/value/wordlist_filename)
        # for wordlist_crack_review.html to render its usual result table,
        # with `added` set so the confirm form itself doesn't render again.
        job = {
            "status": "done",
            "result": {"wallet_path": wallet_path, "found": True, "value": value, "wordlist_filename": wordlist_filename},
        }
        return render_template("wordlist_crack_review.html", job_id=job_id, job=job, added=name)

    def _render_auto_unlock_form(requested_wallet_paths):
        # Shared by the GET confirm page (query-string scoped, fine for a
        # single finding or a short link) and the POST confirm page below
        # (form-body scoped -- for a large bulk selection, since a GET URL
        # with one repeated query param per wallet can exceed the server's
        # URI-length limit long before Flask ever sees the request;
        # confirmed live with a 414 on a bulk "Try unlock selected" click
        # against a large selection).
        known_wallet_paths = _known_wallet_paths()
        scoped_wallet_paths = list(dict.fromkeys(p for p in requested_wallet_paths if p in known_wallet_paths))
        wallet_paths = scoped_wallet_paths or known_wallet_paths

        return render_template(
            "auto_unlock.html",
            network_status=check_network_status(),
            wallet_paths=wallet_paths,
            scoped_wallet_paths=scoped_wallet_paths,
            scoped_wallet_path=scoped_wallet_paths[0] if len(scoped_wallet_paths) == 1 else None,
            error=None,
        )

    @app.route("/auto-unlock", methods=["GET"])
    def auto_unlock_form():
        # Deliberately does NOT call list_vault_entries() here -- confirmed
        # live (same root cause as the 0.32.2 wizard-page fix): a vault
        # round-trip can take 10-15s from this app's own subprocess
        # context, and this app's server is single-threaded, so that would
        # block this page's render (a frequent, should-be-instant action)
        # for everyone. The real vault-entries check still happens in
        # auto_unlock_submit() below -- a less frequent action where
        # "wait a moment before the job starts" is already the expected
        # shape, same as any other job-starting POST in this app.
        #
        # ?wallet_path=<path> (repeatable) scopes the list to just those
        # known wallets -- the "click a finding, try unlock" entry point
        # (findings.html) passes one for a single row. Any value that isn't
        # actually a known wallet path is silently dropped (no error
        # banner for a stale/malformed link) -- if nothing valid survives,
        # falls back to every known wallet, same as the plain
        # /auto-unlock page.
        requested_wallet_paths = [p.strip() for p in request.args.getlist("wallet_path") if p.strip()]
        return _render_auto_unlock_form(requested_wallet_paths)

    @app.route("/auto-unlock/confirm", methods=["POST"])
    def auto_unlock_confirm():
        # POST twin of auto_unlock_form() above, for the Findings bulk
        # "Try unlock selected" action specifically -- a large selection's
        # wallet_path list travels in the POST body (a hidden input per
        # path, built client-side) instead of a GET query string, which
        # has no practical size ceiling the way a URL does. Renders the
        # exact same confirm template; does not start any job (that's
        # still auto_unlock_submit() below, unchanged).
        requested_wallet_paths = [p.strip() for p in request.form.getlist("wallet_path") if p.strip()]
        return _render_auto_unlock_form(requested_wallet_paths)

    @app.route("/auto-unlock", methods=["POST"])
    def auto_unlock_submit():
        # Same re-check, at the moment of the actual request, as
        # item_unlock() -- never trusted from the GET page load. Default
        # (checkbox unchecked) still refuses when online; an explicit
        # allow_online=1 is an informed-choice override, not a bypass.
        network_status = check_network_status()
        allow_online = request.form.get("allow_online") == "1"

        # Carries the GET form's scoping through the POST -- hidden
        # field(s), not re-derived from the query string (this is a
        # POST). One "wallet_path" hidden input for a single-finding
        # scope, or several (same field name, repeated) for the Findings
        # bulk "Try unlock selected" action -- both read the same way.
        requested_wallet_paths = [p.strip() for p in request.form.getlist("wallet_path") if p.strip()]
        known_wallet_paths = _known_wallet_paths()
        scoped_wallet_paths = list(dict.fromkeys(p for p in requested_wallet_paths if p in known_wallet_paths)) or None

        if network_status != "OFFLINE" and not allow_online:
            return (
                render_template(
                    "auto_unlock.html",
                    network_status=network_status,
                    wallet_paths=scoped_wallet_paths or known_wallet_paths,
                    scoped_wallet_paths=scoped_wallet_paths or [],
                    scoped_wallet_path=scoped_wallet_paths[0] if scoped_wallet_paths and len(scoped_wallet_paths) == 1 else None,
                    error=(
                        f"Network status is {network_status}, not OFFLINE. Testing real passwords "
                        "against real wallets is safest with network disabled. Disconnect and try "
                        'again, or check "run anyway" below if you understand the risk and want to '
                        "proceed online."
                    ),
                ),
                409,
            )

        vault_entries = list_vault_entries()
        if not vault_entries:
            return (
                render_template(
                    "auto_unlock.html",
                    network_status=network_status,
                    wallet_paths=scoped_wallet_paths or known_wallet_paths,
                    scoped_wallet_paths=scoped_wallet_paths or [],
                    scoped_wallet_path=scoped_wallet_paths[0] if scoped_wallet_paths and len(scoped_wallet_paths) == 1 else None,
                    error="No enabled vault entries to try. Save at least one password in the vault first.",
                ),
                400,
            )

        if scoped_wallet_paths:
            label = scoped_wallet_paths[0] if len(scoped_wallet_paths) == 1 else f"{len(scoped_wallet_paths)} selected wallets"
        else:
            label = "all known wallets"
        job_id = run_job(
            _run_auto_unlock_job, allow_online=allow_online, wallet_paths=scoped_wallet_paths, secret=True, kind="auto-unlock", label=label
        )
        return redirect(url_for("auto_unlock_status", job_id=job_id))

    @app.route("/auto-unlock/status/<job_id>")
    def auto_unlock_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("auto_unlock_status.html", job_id=job_id, job=job)

    @app.route("/auto-unlock/result/<job_id>")
    def auto_unlock_result(job_id):
        job = consume_job_result(job_id)
        if job is None:
            abort(404)
        return render_template("auto_unlock_result.html", job_id=job_id, job=job)

    @app.route("/item/extract-key", methods=["GET"])
    def item_extract_key_form():
        return render_template("extract_key.html", network_status=check_network_status(), error=None)

    @app.route("/item/extract-key", methods=["POST"])
    def item_extract_key():
        # Re-checked here, at the moment of the actual request -- same
        # discipline as /item/unlock, including the same informed-choice
        # override: default (checkbox unchecked) still refuses, an explicit
        # opt-in is honored.
        network_status = check_network_status()
        allow_online = request.form.get("allow_online") == "1"

        if network_status != "OFFLINE" and not allow_online:
            return (
                render_template(
                    "extract_key.html",
                    network_status=network_status,
                    error=(
                        f"Network status is {network_status}, not OFFLINE. Extracting a real private "
                        "key is safest with network disabled. Disconnect and try again, or check "
                        '"run anyway" below if you understand the risk and want to proceed online.'
                    ),
                ),
                409,
            )

        wallet_path = (request.form.get("wallet_path") or "").strip()
        address = (request.form.get("address") or "").strip()

        if not wallet_path or not Path(wallet_path).is_file():
            return render_template("extract_key.html", network_status=network_status, error=f"Not a file: {wallet_path}"), 400
        if not address:
            return render_template("extract_key.html", network_status=network_status, error="Enter the address to extract a key for."), 400

        job_id = run_job(
            extract_wif_for_address, wallet_path, address, allow_online=allow_online, secret=True, kind="extract-key", label=f"{address} ({wallet_path})"
        )
        return redirect(url_for("item_extract_key_status", job_id=job_id))

    @app.route("/item/extract-key-status/<job_id>")
    def item_extract_key_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("extract_key_status.html", job_id=job_id, job=job)

    @app.route("/item/extract-key-result/<job_id>")
    def item_extract_key_result(job_id):
        job = consume_job_result(job_id)
        if job is None:
            abort(404)
        return render_template("extract_key_result.html", job_id=job_id, job=job)

    def _render_extract_keys_bulk_form(requested_pairs):
        # Shared by the GET confirm page (query-string scoped) and the
        # POST confirm page below (form-body scoped -- needed for a large
        # bulk selection, same 414-URI-too-long failure mode as
        # auto-unlock's bulk Try-unlock, and for the same reason: one
        # repeated query param per selected pair has no practical size
        # ceiling in a POST body the way it does in a GET URL).
        known_pairs = _extractable_pairs()
        scoped_pairs = list(dict.fromkeys(p for p in requested_pairs if p in known_pairs))

        return render_template(
            "extract_keys_bulk.html",
            network_status=check_network_status(),
            pairs=_pairs_context(scoped_pairs),
            error=None,
        )

    @app.route("/extract-keys-bulk", methods=["GET"])
    def extract_keys_bulk_form():
        # bpk-02: mirrors auto_unlock_form()'s shape, but keyed on
        # (wallet_path, address) pairs instead of wallet paths alone --
        # extraction is per-address, so a wallet-only scope isn't enough
        # here (one wallet can legitimately have several extractable
        # addresses, each needing its own real extraction). Repeated
        # ?pair=<wallet_path>\t<address> query params, the same
        # tab-separated encoding findings.js already uses for its coin/
        # address bulk-watch selection. Scoped down to the cache's current
        # "key"-type candidate set here too (not just on the POST) so a
        # stale/crafted link can't populate the confirm page with a bogus
        # row -- the real security-relevant re-check still happens again
        # in extract_keys_bulk_submit(), never trusted from this GET alone.
        requested_pairs = _parse_pair_params(request.args.getlist("pair"))
        return _render_extract_keys_bulk_form(requested_pairs)

    @app.route("/extract-keys-bulk/confirm", methods=["POST"])
    def extract_keys_bulk_confirm():
        # POST twin of extract_keys_bulk_form() above, for the Findings
        # bulk "Extract keys selected" action -- a large selection's pair
        # list travels in the POST body (a hidden input per pair, built
        # client-side) instead of a GET query string. Renders the exact
        # same confirm template; does not run any extraction (that's
        # still extract_keys_bulk_submit() below, unchanged).
        requested_pairs = _parse_pair_params(request.form.getlist("pair"))
        return _render_extract_keys_bulk_form(requested_pairs)

    @app.route("/extract-keys-bulk", methods=["POST"])
    def extract_keys_bulk_submit():
        # Same re-check, at the moment of the actual request, as
        # auto_unlock_submit()/item_extract_key() -- never trusted from the
        # GET page load. Default (checkbox unchecked) still refuses when
        # online; an explicit allow_online=1 is an informed-choice
        # override, not a bypass.
        network_status = check_network_status()
        allow_online = request.form.get("allow_online") == "1"

        # Re-derives the real candidate set from credential_status_index()
        # rather than trusting the submitted pairs -- drops any pair that
        # isn't cached as key_type == "key" right now, even if the client
        # somehow sent one (stale page, crafted request). This is the
        # actual security-relevant filter; the GET confirm page's filtering
        # above is a UX nicety, not a substitute for this.
        requested_pairs = _parse_pair_params(request.form.getlist("pair"))
        known_pairs = _extractable_pairs()
        scoped_pairs = list(dict.fromkeys(p for p in requested_pairs if p in known_pairs))

        if network_status != "OFFLINE" and not allow_online:
            return (
                render_template(
                    "extract_keys_bulk.html",
                    network_status=network_status,
                    pairs=_pairs_context(scoped_pairs),
                    error=(
                        f"Network status is {network_status}, not OFFLINE. Extracting real private "
                        "keys is safest with network disabled. Disconnect and try again, or check "
                        '"run anyway" below if you understand the risk and want to proceed online.'
                    ),
                ),
                409,
            )

        if not scoped_pairs:
            return (
                render_template(
                    "extract_keys_bulk.html",
                    network_status=network_status,
                    pairs=[],
                    error=(
                        "None of the submitted findings are currently cached as having a known "
                        'extractable key. Run "Check credential status" again if the cache may be '
                        "stale, then re-select from Findings."
                    ),
                ),
                400,
            )

        label = (
            f"{scoped_pairs[0][1]} ({scoped_pairs[0][0]})"
            if len(scoped_pairs) == 1
            else f"{len(scoped_pairs)} selected keys"
        )
        job_id = run_job(
            _run_bulk_extract_key_job,
            allow_online=allow_online,
            pairs=scoped_pairs,
            secret=True,
            kind="extract-key-bulk",
            label=label,
        )
        return redirect(url_for("extract_keys_bulk_status", job_id=job_id))

    @app.route("/extract-keys-bulk/status/<job_id>")
    def extract_keys_bulk_status(job_id):
        job = get_job(job_id)
        if job is None:
            abort(404)
        return render_template("extract_keys_bulk_status.html", job_id=job_id, job=job)

    @app.route("/extract-keys-bulk/result/<job_id>")
    def extract_keys_bulk_result(job_id):
        job = consume_job_result(job_id)
        if job is None:
            abort(404)
        return render_template("extract_keys_bulk_result.html", job_id=job_id, job=job)

    @app.route("/findings")
    def findings_page():
        include_archived = request.args.get("include_archived") == "1"

        # ccu-02: cheap, always-live per-wallet unlock-status join, plus a
        # persistent summary of the most recent bulk Try-unlock batch --
        # both sourced entirely from auto_unlock_history.py's existing
        # data, no new schema/job. See "Last batch" below for the banner.
        history_runs = list_auto_unlock_history()
        last_batch = None
        if history_runs:
            latest_run = history_runs[0]
            unlocked = sum(1 for w in latest_run["wallets"] if w["matched"])
            last_batch = {
                "unlocked": unlocked,
                "no_match": len(latest_run["wallets"]) - unlocked,
                "run_at": latest_run["run_at"],
            }

        findings = list_findings(include_archived=include_archived)

        # ccu-03: credential_status_index() only ever reads what a past
        # "Check credential status" background job already recorded --
        # never runs the BDB scan itself here, same discipline as
        # unlock_status_by_path above. source_exists_by_path is a cheap
        # filesystem stat() per distinct source_path (not the expensive
        # full-file scan this cache exists to avoid) -- lets the badge
        # tell "missing/moved file" apart from "not yet checked" without
        # a background job for something this cheap.
        source_exists_by_path = {
            f["source_path"]: Path(f["source_path"]).is_file() for f in findings if f.get("source_path")
        }

        return render_template(
            "findings.html",
            findings=findings,
            include_archived=include_archived,
            overlap_count=len(find_overlap_addresses()),
            related_count=len(compute_confidence_scores(_known_bitcoin_addresses())),
            unlock_status_by_path=latest_status_by_wallet_path(),
            last_batch=last_batch,
            credential_status_by_path=credential_status_index(),
            source_exists_by_path=source_exists_by_path,
        )

    @app.route("/findings/related")
    def findings_related():
        return render_template("related_accounts.html", candidates=compute_confidence_scores(_known_bitcoin_addresses()))

    @app.route("/findings/archive", methods=["POST"])
    def findings_archive():
        archive(request.form.get("coin"), request.form.get("address"))
        return redirect(url_for("findings_page"))

    @app.route("/findings/unarchive", methods=["POST"])
    def findings_unarchive():
        unarchive(request.form.get("coin"), request.form.get("address"))
        return redirect(url_for("findings_page", include_archived="1"))

    @app.route("/findings/archive-all-zero", methods=["POST"])
    def findings_archive_all_zero():
        archive_all_zero_balance()
        return redirect(url_for("findings_page"))

    @app.route("/findings/watch", methods=["POST"])
    def findings_watch():
        set_watched(request.form.get("coin"), request.form.get("address"), True, note=(request.form.get("note") or "").strip())
        return redirect(url_for("findings_page", include_archived="1" if request.form.get("include_archived") == "1" else None))

    @app.route("/findings/watch-bulk", methods=["POST"])
    def findings_watch_bulk():
        # Bulk "Watch selected" from the Findings bulk-action bar -- any
        # coin qualifies (unlike the Bitcoin-only Graph/Check-fork-coins
        # bulk tools). One optional note applies to every checked finding
        # rather than requiring the same note typed N times. `selection`
        # is one "coin\taddress" pair per line, built client-side from the
        # checked .bulk-select boxes (each of which carries its own coin
        # via a data attribute, since address alone doesn't disambiguate
        # across coins).
        note = (request.form.get("note") or "").strip()
        for line in _split_lines(request.form.get("selection")):
            coin, _, address = line.partition("\t")
            if coin and address:
                set_watched(coin, address, True, note=note)
        return redirect(url_for("findings_page", include_archived="1" if request.form.get("include_archived") == "1" else None))

    @app.route("/findings/unwatch", methods=["POST"])
    def findings_unwatch():
        set_watched(request.form.get("coin"), request.form.get("address"), False)
        return redirect(url_for("findings_page", include_archived="1" if request.form.get("include_archived") == "1" else None))

    @app.route("/findings/check-credential-status", methods=["POST"])
    def findings_check_credential_status():
        # ccu-03: mirrors "Try unlock selected"'s bulk scoping (checked
        # rows' source paths, filtered down to known wallet files), but
        # -- unlike Try-unlock -- starts the background job directly from
        # this one POST instead of first navigating to a confirmation
        # page. Try-unlock's confirm page exists for its network/vault
        # safety gates; this scan has neither (it never leaves the
        # machine, never touches the vault, and never reads private key
        # material -- see credential_scan_cache.scan_wallet_key_types),
        # so there's nothing to confirm. What still holds, same as every
        # other job-starting route: the scan itself only ever runs inside
        # run_job()'s background thread, never synchronously on this
        # request.
        requested_wallet_paths = _split_lines(request.form.get("wallet_paths"))
        known_wallet_paths = _known_wallet_paths()
        scoped_wallet_paths = list(dict.fromkeys(p for p in requested_wallet_paths if p in known_wallet_paths))
        if not scoped_wallet_paths:
            return redirect(url_for("findings_page"))

        label = (
            scoped_wallet_paths[0] if len(scoped_wallet_paths) == 1 else f"{len(scoped_wallet_paths)} selected wallet(s)"
        )
        # Not secret=True -- this job never reads private key material
        # (only addresses + a key_type label), so its result is safe to
        # leave visible through the normal get_job()/item_result.html
        # path, unlike extract-key/auto-unlock.
        job_id = run_job(run_credential_scan, scoped_wallet_paths, kind="credential-scan", label=label)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/findings/clear-all", methods=["POST"])
    def findings_clear_all():
        clear_all_findings()
        return redirect(url_for("findings_page"))

    # --- scpi-02: Staged Files review page -----------------------------
    # scpi-01 auto-stages a real copy of every finding's backing wallet
    # file into local staging + records it in staging_index.py, but until
    # now there was no page to look at what's been staged or decide what
    # to do with each entry. 3 plain-instant-POST actions, same shape as
    # findings.html's per-row Watch/Archive -- no JS modal, no confirm
    # page.

    @app.route("/staged-files")
    def staged_files_page():
        entries = list_staged_entries(db_path=STAGING_INDEX_DB_PATH)
        return render_template(
            "staged_files.html",
            entries=entries,
            reverify_path=request.args.get("reverify_path"),
            reverify_status=request.args.get("reverify_status"),
        )

    @app.route("/staged-files/keep", methods=["POST"])
    def staged_files_keep():
        # Reversible, informational -- marks decision='keep'. Nothing
        # else about the entry (or any real file) changes.
        staged_path = request.form.get("staged_path")
        if staged_path:
            set_staged_decision(staged_path, "keep", db_path=STAGING_INDEX_DB_PATH)
        return redirect(url_for("staged_files_page"))

    @app.route("/staged-files/reverify", methods=["POST"])
    def staged_files_reverify():
        # Read-only against the real original file -- one stat() call,
        # never writes/deletes/moves anything anywhere. Reports the live
        # result back via query params so the page can show a clear
        # "still there" vs "missing" result for the row just checked.
        staged_path = request.form.get("staged_path")
        entry = get_staged_entry(staged_path, db_path=STAGING_INDEX_DB_PATH) if staged_path else None
        status = "exists" if entry and Path(entry["original_source_path"]).is_file() else "missing"
        return redirect(url_for("staged_files_page", reverify_path=staged_path, reverify_status=status))

    @app.route("/staged-files/archive", methods=["POST"])
    def staged_files_archive():
        # CRITICAL SCOPE LIMIT (scpi-02, confirmed explicitly in the
        # design discussion): this ONLY ever writes to staging_index.db
        # via set_staged_decision -- it must NEVER delete, move, rename,
        # or otherwise touch the real file at original_source_path (or
        # the staged copy). See
        # tests/test_web_app_staged_files.py::test_archive_and_forget_never_touches_the_real_original_file
        # for the explicit proof. Actually deleting a user's real source
        # file is out of scope for this whole epic, not a follow-up --
        # do not "improve" this into a real delete.
        staged_path = request.form.get("staged_path")
        if staged_path:
            set_staged_decision(staged_path, "archived", db_path=STAGING_INDEX_DB_PATH)
        return redirect(url_for("staged_files_page"))

    @app.route("/findings/group-view")
    def group_view_page():
        return render_template("group_view.html", overlaps=find_overlap_addresses(), runs=list_crawl_runs())

    @app.route("/findings/group-view/clear", methods=["POST"])
    def group_view_clear():
        clear_all_crawl_runs()
        return redirect(url_for("group_view_page"))

    @app.route("/findings/group-view/graph")
    def group_view_graph():
        # mcrg-01: the real combined graph for 2+ saved runs at once (today
        # a saved run's graph can only ever be viewed alone, right when its
        # job first finishes). mcrg-02 adds the cross-group overlap signal
        # on top: which nodes were found by 2+ of THESE selected run_ids
        # (not globally -- get_cross_group_overlap, not find_overlap_addresses).
        raw_run_ids = (request.args.get("run_ids") or "").strip()
        parts = [p.strip() for p in raw_run_ids.split(",") if p.strip()]
        if not parts:
            return render_template("group_view_graph.html", error="Select at least one saved crawl run (run_ids is missing or empty).", run_ids=[]), 400
        try:
            run_ids = [int(p) for p in parts]
        except ValueError:
            return render_template("group_view_graph.html", error=f"run_ids must be a comma-separated list of integers, got: {raw_run_ids!r}", run_ids=[]), 400

        data = get_runs_graph_data(run_ids)
        if not data["nodes"]:
            return render_template("group_view_graph.html", error=f"No saved crawl run data found for run_ids: {run_ids}.", run_ids=run_ids), 400

        # graph.js's existing contract is one JSON blob keyed by address,
        # each entry carrying at most one "discovered_via" edge (the
        # single-run crawl-result shape it was built against) -- reused
        # unchanged for this story, so the full run_edges set gets folded
        # down to one inbound edge per node the same way. A dangling edge
        # whose source fell out of the combined node set (e.g. it hit the
        # per-run 200-address cap) is dropped rather than handed to
        # Cytoscape as a reference to a node that doesn't exist.
        incoming_edge = {}
        for edge in data["edges"]:
            incoming_edge.setdefault(edge["to_address"], edge["from_address"])

        # mcrg-02: which of THESE selected run_ids independently found each
        # address -- run_id-set-scoped, not find_overlap_addresses' global
        # answer. Every node gets a "cross_group" list (possibly empty, but
        # always present so graph.js never has to guess between "no overlap"
        # and "no data") of the real run/seed evidence behind it -- never a
        # bare "overlap: true" flag with nothing to back it up.
        cross_group = get_cross_group_overlap(run_ids)

        graph_nodes = {
            address: {
                **info,
                "discovered_via": incoming_edge.get(address) if incoming_edge.get(address) in data["nodes"] else None,
                "cross_group": cross_group.get(address, []),
            }
            for address, info in data["nodes"].items()
        }

        return render_template(
            "group_view_graph.html",
            error=None,
            run_ids=run_ids,
            nodes=graph_nodes,
            node_count=len(graph_nodes),
            edge_count=len(data["edges"]),
        )

    @app.route("/item/stage", methods=["POST"])
    def item_stage():
        file_path = (request.form.get("file_path") or "").strip()
        staging_dir = (request.form.get("staging_dir") or "").strip() or str(DEFAULT_STAGING_DIR)

        source = Path(file_path)
        if not file_path or not source.is_file():
            return render_template("index.html", error=f"Not a file: {file_path}"), 400

        destination_dir = Path(staging_dir)
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / source.name

        if destination.exists():
            return (
                render_template(
                    "index.html",
                    error=f"Refusing to overwrite existing staged file: {destination}",
                ),
                409,
            )

        shutil.copy2(source, destination)
        return render_template("index.html", error=None, staged=str(destination))

    @app.route("/drive")
    def drive_form():
        return render_template("drive.html", error=None)

    @app.route("/drive/scan", methods=["POST"])
    def drive_scan():
        output_dir = (request.form.get("output_dir") or "").strip()
        query = (request.form.get("query") or "").strip() or None
        if not output_dir:
            return render_template("drive.html", error="Enter a local output directory."), 400

        job_id = create_job(kind="drive-scan", label=output_dir)
        start_job(job_id, _run_drive_scan_job, output_dir, query, job_id)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/gmail")
    def gmail_form():
        return render_template(
            "gmail.html",
            bound=is_gmail_bound(),
            default_queries=DEFAULT_GMAIL_QUERIES,
            default_output_dir=str(DEFAULT_OUTPUT_ROOT / "gmail"),
            error=None,
        )

    @app.route("/gmail/connect", methods=["POST"])
    def gmail_connect():
        client_id = (request.form.get("client_id") or "").strip()
        client_secret = request.form.get("client_secret") or ""
        if not client_id or not client_secret:
            return (
                render_template(
                    "gmail.html",
                    bound=is_gmail_bound(),
                    default_queries=DEFAULT_GMAIL_QUERIES,
                    default_output_dir=str(DEFAULT_OUTPUT_ROOT / "gmail"),
                    error="Enter both the client ID and client secret.",
                ),
                400,
            )

        job_id = create_job(kind="gmail-connect", label="Gmail")
        start_job(job_id, _run_gmail_connect_job, client_id, client_secret, job_id)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/gmail/disconnect", methods=["POST"])
    def gmail_disconnect():
        unbind_gmail_account()
        return redirect(url_for("gmail_form"))

    @app.route("/gmail/search", methods=["POST"])
    def gmail_search():
        if not is_gmail_bound():
            abort(409)

        output_dir = (request.form.get("output_dir") or "").strip() or str(DEFAULT_OUTPUT_ROOT / "gmail")
        queries = [q.strip() for q in (request.form.get("queries") or "").splitlines() if q.strip()] or None

        job_id = create_job(kind="gmail-scan", label="Gmail search")
        start_job(job_id, _run_gmail_scan_job, output_dir, queries, job_id)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/targets")
    def targets_page():
        return render_template("targets.html", targets=list_targets(), volumes=list_mounted_volumes(), excludes=list_excludes(), error=None)

    @app.route("/targets/add", methods=["POST"])
    def targets_add():
        label = (request.form.get("label") or "").strip()
        path = (request.form.get("path") or "").strip()
        kind = (request.form.get("kind") or "local").strip()
        if not label or not path:
            return render_template("targets.html", targets=list_targets(), volumes=list_mounted_volumes(), excludes=list_excludes(), error="Enter both a label and a path."), 400

        add_target(label, path, kind)
        return redirect(url_for("targets_page"))

    @app.route("/targets/remove", methods=["POST"])
    def targets_remove():
        label = (request.form.get("label") or "").strip()
        remove_target(label)
        return redirect(url_for("targets_page"))

    @app.route("/targets/excludes/add", methods=["POST"])
    def targets_excludes_add():
        path = (request.form.get("path") or "").strip()
        if not path:
            return render_template("targets.html", targets=list_targets(), volumes=list_mounted_volumes(), excludes=list_excludes(), error="Enter a path to exclude."), 400

        add_exclude(path)
        return redirect(url_for("targets_page"))

    @app.route("/targets/excludes/remove", methods=["POST"])
    def targets_excludes_remove():
        remove_exclude((request.form.get("path") or "").strip())
        return redirect(url_for("targets_page"))

    @app.route("/mounts")
    def mounts_page():
        return render_template(
            "mounts.html",
            remotes=_remote_summaries(),
            mounts=_mounts_with_log_tail(),
            rclone_installed=is_rclone_installed(),
            default_mount_point=str(Path.home() / "gdrive-mount"),
            error=None,
        )

    @app.route("/mounts/install-rclone", methods=["POST"])
    def mounts_install_rclone():
        job_id = create_job(kind="install-rclone", label="rclone")
        start_job(job_id, _run_install_rclone_job, job_id)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/mounts/mount", methods=["POST"])
    def mounts_mount():
        remote_name = (request.form.get("remote_name") or "").strip()
        mount_point = (request.form.get("mount_point") or "").strip()
        if not remote_name or not mount_point:
            return render_template("mounts.html", remotes=_remote_summaries(), mounts=_mounts_with_log_tail(), error="Enter both a remote and a mount point."), 400

        mount(remote_name, mount_point)
        return redirect(url_for("mounts_page"))

    @app.route("/mounts/unmount", methods=["POST"])
    def mounts_unmount():
        remote_name = (request.form.get("remote_name") or "").strip()
        unmount(remote_name)
        return redirect(url_for("mounts_page"))

    @app.route("/mounts/remove", methods=["POST"])
    def mounts_remove():
        remote_name = (request.form.get("remote_name") or "").strip()
        if remote_name:
            remove_remote(remote_name)
        return redirect(url_for("mounts_page"))

    @app.route("/mounts/bind", methods=["POST"])
    def mounts_bind():
        remote_name = (request.form.get("remote_name") or "").strip()
        mount_point = (request.form.get("mount_point") or "").strip()
        kind = (request.form.get("kind") or "gdrive-mount").strip()

        if not is_mounted(remote_name):
            return (
                render_template(
                    "mounts.html",
                    remotes=_remote_summaries(),
                    mounts=_mounts_with_log_tail(),
                    error=f"{remote_name} is not actually mounted right now -- refusing to bind it as a scan target. Mount it first.",
                ),
                409,
            )

        add_target(remote_name, mount_point, kind)
        return redirect(url_for("targets_page"))

    @app.route("/mounts/update-credentials", methods=["POST"])
    def mounts_update_credentials():
        """
        Attaches a dedicated Google OAuth client to a remote that already
        exists -- the actual fix for the mount dying every 20-30 minutes
        under a shared, globally rate-limited default client (see
        web/mounts.py's mount() docstring). Backgrounded the same way
        wizard_cloud_connect() backgrounds create_remote(): the underlying
        `rclone config update` call blocks on a real browser-based OAuth
        handshake, which must never sit on the request thread.
        """
        remote_name = (request.form.get("remote_name") or "").strip()
        client_id = (request.form.get("client_id") or "").strip()
        client_secret = request.form.get("client_secret") or ""

        if not remote_name:
            return render_template("mounts.html", remotes=_remote_summaries(), mounts=_mounts_with_log_tail(), error="Missing remote name."), 400

        job_id = create_job(kind="update-remote-credentials", label=remote_name)
        start_job(job_id, _run_update_remote_credentials_job, job_id, remote_name, client_id, client_secret)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/mounts/settings", methods=["POST"])
    def mounts_settings():
        """
        Saves per-remote --checkers/--tpslimit tuning (gmc-03) -- a fast,
        local JSON write (save_mount_settings()), so unlike
        mounts_update_credentials()/mounts_test() this runs synchronously
        on the request thread rather than through create_job()/start_job();
        there's no blocking OAuth handshake or bounded mount+read cycle
        here to keep off it, matching mounts_mount()'s own synchronous
        pattern just above. Validation (positive integers only) happens
        inside save_mount_settings() itself, before any value could ever
        reach an rclone command line -- a ValueError from it is rendered
        back as a 400, the same shape mounts_mount()'s own missing-field
        400 already uses.
        """
        remote_name = (request.form.get("remote_name") or "").strip()
        if not remote_name:
            return render_template("mounts.html", remotes=_remote_summaries(), mounts=_mounts_with_log_tail(), error="Missing remote name."), 400

        try:
            save_mount_settings(remote_name, request.form.get("checkers"), request.form.get("tpslimit"))
        except ValueError as e:
            return render_template("mounts.html", remotes=_remote_summaries(), mounts=_mounts_with_log_tail(), error=str(e)), 400

        return redirect(url_for("mounts_page"))

    @app.route("/mounts/test", methods=["POST"])
    def mounts_test():
        """
        Bounded, real "does this actually hold up" check the user can run
        any time -- mounts remote_name to a throwaway temp directory, does
        a real read through it, and unmounts again (see test_mount()'s
        docstring in web/mounts.py). Backgrounded the same way
        mounts_update_credentials() backgrounds update_remote_credentials():
        a real mount+read cycle can take up to test_mount()'s own timeout,
        which must never sit on the request thread. Refuses (409) a second
        concurrent test against the same remote, mirroring mounts_bind()'s
        refusal on an unhealthy mount -- a test-mount could itself trip the
        same rate limiting it exists to detect if run back-to-back against
        the same remote.
        """
        remote_name = (request.form.get("remote_name") or "").strip()
        if not remote_name:
            return render_template("mounts.html", remotes=_remote_summaries(), mounts=_mounts_with_log_tail(), error="Missing remote name."), 400

        existing_job_id = _running_test_mount_job_for(remote_name)
        if existing_job_id:
            return (
                render_template(
                    "mounts.html",
                    remotes=_remote_summaries(),
                    mounts=_mounts_with_log_tail(),
                    error=f"A connection test is already running for '{remote_name}' -- wait for it to finish before starting another.",
                ),
                409,
            )

        job_id = create_job(kind="test-mount", label=remote_name)
        start_job(job_id, _run_test_mount_job, remote_name)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/vault")
    def vault_page():
        return render_template("vault.html", entries=list_vault_entries(), error=None)

    @app.route("/vault/add", methods=["POST"])
    def vault_add():
        name = (request.form.get("name") or "").strip()
        value = request.form.get("value") or ""
        description = (request.form.get("description") or "").strip()

        if not name or not value:
            return render_template("vault.html", entries=list_vault_entries(), error="Enter both a label and a value."), 400

        # Written to a local temp file server-side, then handed to Portunus
        # by path -- the raw value never travels as a CLI argument or in
        # this route's own memory beyond this call.
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(value)
            value_path = f.name

        try:
            add_vault_entry(name, value_path, description=description)
        finally:
            Path(value_path).unlink(missing_ok=True)
        return redirect(url_for("vault_page"))

    @app.route("/vault/revoke", methods=["POST"])
    def vault_revoke():
        revoke_vault_entry((request.form.get("name") or "").strip())
        return redirect(url_for("vault_page"))

    @app.route("/vault/edit", methods=["POST"])
    def vault_edit():
        edit_vault_entry((request.form.get("name") or "").strip(), (request.form.get("description") or "").strip())
        return redirect(url_for("vault_page"))

    @app.route("/vault/reveal", methods=["POST"])
    def vault_reveal():
        """
        Synchronous, not a backgrounded job -- mirrors item_unlock()'s
        existing inline resolve_vault_entries_with_values() use. No job
        entry is ever created for a reveal, so it never surfaces via
        /jobs' generic listing either -- a strictly smaller exposure
        surface than the job-based once-only pattern used elsewhere.
        """
        name = (request.form.get("name") or "").strip()
        if not name:
            return render_template("vault.html", entries=list_vault_entries(), error="Enter a vault entry to reveal."), 400

        try:
            [(_, value)] = resolve_vault_entries_with_values([name])
        except RuntimeError as e:
            return render_template("vault.html", entries=list_vault_entries(), error=str(e)), 400

        return render_template("vault_reveal_result.html", name=name, value=value)

    @app.route("/auto-unlock/history")
    def auto_unlock_history_page():
        return render_template("auto_unlock_history.html", runs=list_auto_unlock_history())

    @app.route("/auto-unlock/history/clear", methods=["POST"])
    def auto_unlock_history_clear():
        clear_auto_unlock_history()
        return redirect(url_for("auto_unlock_history_page"))

    @app.route("/wizard")
    def wizard_start():
        return render_template("wizard_start.html")

    @app.route("/wizard/choose", methods=["POST"])
    def wizard_choose():
        target_type = (request.form.get("target_type") or "").strip()
        if target_type == "local":
            return redirect(url_for("index"))
        if target_type == "volume":
            return redirect(url_for("targets_page"))
        if target_type in ("gdrive", "gcs"):
            return redirect(url_for("wizard_cloud", kind=target_type))
        return redirect(url_for("wizard_start"))

    @app.route("/wizard/cloud")
    def wizard_cloud():
        kind = request.args.get("kind", "gdrive")
        return render_template(
            "wizard_cloud.html",
            kind=kind,
            rclone_installed=is_rclone_installed(),
            remotes=_remote_summaries(),
            scope_choices=SCOPE_CHOICES,
            default_scope=DEFAULT_SCOPE,
        )

    @app.route("/wizard/cloud/connect", methods=["POST"])
    def wizard_cloud_connect():
        kind = (request.form.get("kind") or "gdrive").strip()
        remote_name = (request.form.get("remote_name") or "").strip()
        scope = (request.form.get("scope") or DEFAULT_SCOPE).strip()
        client_id = (request.form.get("client_id") or "").strip()
        client_secret = request.form.get("client_secret") or ""

        if not remote_name:
            return (
                render_template(
                    "wizard_cloud.html",
                    kind=kind,
                    rclone_installed=is_rclone_installed(),
                    remotes=_remote_summaries(),
                    scope_choices=SCOPE_CHOICES,
                    default_scope=DEFAULT_SCOPE,
                    error="Enter a name for this connection.",
                ),
                400,
            )

        job_id = create_job(kind="connect-remote", label=remote_name)
        start_job(job_id, _run_connect_remote_job, job_id, remote_name, kind, client_id, client_secret, scope)
        return redirect(url_for("item_result", job_id=job_id))

    @app.route("/ai-assist/status")
    def ai_assist_status():
        """
        Deliberately its own endpoint, fetched by JS after the wizard page
        has already rendered, never inline in wizard_cloud()'s own render.
        has_api_key() calls into the vault (Portunus), which -- confirmed
        live -- can take upwards of 10-15s to answer from this app's own
        subprocess context (its own agent-facing gating, not a bug in this
        call), even though the same call from a normal terminal is instant.
        Blocking the wizard's main page render on that would make the
        whole page look hung for that long; this way only the small AI
        panel waits, while the actual setup form is usable immediately.
        """
        return {"has_key": ai_assist.has_api_key()}

    @app.route("/ai-assist/ask", methods=["POST"])
    def ai_assist_ask():
        question = (request.get_json(silent=True) or {}).get("question", "").strip()
        if not question:
            return {"ok": False, "error": "Ask something first."}, 400
        try:
            answer = ai_assist.ask(question)
        except RuntimeError as err:
            return {"ok": False, "error": str(err)}, 400
        return {"ok": True, "answer": answer}

    @app.route("/ai-assist/key", methods=["POST"])
    def ai_assist_key():
        api_key = (request.form.get("api_key") or "").strip()
        if api_key:
            ai_assist.set_api_key(api_key)
        return redirect(url_for("wizard_cloud", kind=request.form.get("kind", "gdrive")))

    @app.route("/ai-assist/key/clear", methods=["POST"])
    def ai_assist_key_clear():
        ai_assist.clear_api_key()
        return redirect(url_for("wizard_cloud", kind=request.form.get("kind", "gdrive")))

    @app.route("/jobs")
    def jobs_page():
        return render_template("jobs.html", jobs=list_jobs(), status_endpoint=_job_status_endpoint)

    @app.route("/jobs/<job_id>/pause", methods=["POST"])
    def pause_job_route(job_id):
        """
        Cooperative pause (sse-04) -- sets the pause flag on whichever
        checkpoint file(s) this job's own stage(s) actually check, via a
        fresh connection opened directly against checkpoint_path (see
        tools.checkpoint_store.request_pause_for -- deliberately not a
        full CheckpointStore, so this route never needs to know the
        run_key the running stage itself opened it with). Nothing here
        stops the job immediately: it stops on its own, cleanly, the next
        time its own worker loop checks in at a checkpoint flush, and
        only after whatever unit(s) are already in flight finish.
        """
        job = get_job(job_id)
        if job is None:
            abort(404)

        if job["status"] == "running":
            for path in _job_checkpoint_paths(job):
                request_pause_for(path)

        return redirect(url_for("jobs_page"))

    @app.route("/jobs/<job_id>/resume", methods=["POST"])
    def resume_job_route(job_id):
        """
        Resuming a paused job is: clear the pause flag(s), then
        re-dispatch the exact same stage function against the exact same
        checkpoint_path/output_dir as a brand new job -- already-completed
        units are skipped automatically (CheckpointStore.is_completed()),
        identical mechanism to today's crash-resume, just user-triggered
        here instead of only ever crash-triggered.
        """
        job = get_job(job_id)
        if job is None or job["status"] != "paused":
            abort(404)

        checkpoint_path = job.get("checkpoint_path")
        paths = _job_checkpoint_paths(job)
        if not checkpoint_path or not paths:
            abort(400)

        for path in paths:
            clear_pause_for(path)

        if job["kind"] == "find":
            input_dir = job["label"]
            # index_db_path (the dedup-index toggle) isn't recorded on the
            # job today -- a resumed "find" job runs without it. A known,
            # small trade-off: it only ever skips re-analyzing a file
            # whose exact content is already indexed elsewhere, never
            # affects correctness of a resumed run.
            new_job_id = create_job(kind="find", label=input_dir, checkpoint_path=checkpoint_path)
            start_job(new_job_id, _run_find_job, input_dir, new_job_id)
            return redirect(url_for("scan_status", job_id=new_job_id))

        if job["kind"] == "check-balances":
            output_dir = str(Path(checkpoint_path).parent.parent)
            new_job_id = create_job(kind="check-balances", label=job["label"], checkpoint_path=checkpoint_path)
            start_job(new_job_id, _run_check_balances_job, output_dir, new_job_id, job["label"])
            return redirect(url_for("scan_balances_status", job_id=new_job_id))

        abort(400)

    @app.route("/network")
    def network_page():
        return render_template("network.html", network_status=check_network_status())

    @app.route("/update")
    def update_page():
        return render_template("update.html", status=check_for_update(), result=None)

    @app.route("/update/run", methods=["POST"])
    def update_run():
        result = perform_update()
        return render_template("update.html", status=check_for_update(), result=result)

    @app.route("/settings")
    def settings_page():
        return render_template("settings.html", palettes=PALETTES)

    return app


# Single source of truth for both the top nav (base.html, one link per
# group, pointing at the group's first tab) and each grouped page's own
# in-page tab strip (_macros.html's group_tabs()) -- one list to keep in
# sync instead of two. Update is listed before Network on purpose (top of
# About): the two used to be a dropdown where the "About" link and the
# "Network" item landed on the same page, which read as pointless -- real
# on-page tabs plus a deliberate order fixes both complaints at once.
_NAV_GROUPS = {
    "sources": {"label": "Sources", "tabs": [("Scan", "index"), ("Mounts", "mounts_page"), ("Google Drive", "drive_form"), ("Gmail", "gmail_form"), ("Saved folders", "targets_page")]},
    "unlock": {"label": "Unlock", "tabs": [("Try", "item_unlock_form"), ("Crack wordlist", "wordlist_crack_form"), ("Vault", "vault_page"), ("Extract Key", "item_extract_key_form")]},
    "about": {"label": "About", "tabs": [("Update", "update_page"), ("Network", "network_page")]},
}

_NAV_GROUP_BY_ENDPOINT = {
    # Sources -- everything about acquiring/choosing what to scan, plus the scan action itself.
    "index": "sources",
    "scan_index_clear": "sources",
    "lookup_form": "sources",
    "lookup_submit": "sources",
    "wizard_start": "sources",
    "wizard_choose": "sources",
    "wizard_cloud": "sources",
    "wizard_cloud_connect": "sources",
    "ai_assist_status": "sources",
    "ai_assist_ask": "sources",
    "ai_assist_key": "sources",
    "ai_assist_key_clear": "sources",
    "targets_page": "sources",
    "targets_add": "sources",
    "targets_remove": "sources",
    "targets_excludes_add": "sources",
    "targets_excludes_remove": "sources",
    "mounts_page": "sources",
    "mounts_install_rclone": "sources",
    "mounts_mount": "sources",
    "mounts_unmount": "sources",
    "mounts_remove": "sources",
    "mounts_bind": "sources",
    "mounts_test": "sources",
    "mounts_settings": "sources",
    "drive_form": "sources",
    "drive_scan": "sources",
    "gmail_form": "sources",
    "gmail_connect": "sources",
    "gmail_disconnect": "sources",
    "gmail_search": "sources",
    "start_scan": "sources",
    "start_scan_mounts": "sources",
    "scan_status": "sources",
    "scan_check_balances": "sources",
    "scan_check_balances_selected": "sources",
    "scan_balances_status": "sources",
    "scans_page": "sources",
    "scans_clear": "sources",
    "scan_view": "sources",
    "scans_view_check_balances": "sources",
    "scans_view_check_balances_selected": "sources",
    "item_scan_wallet_dat": "sources",
    # Unlock -- testing/saving passwords, extracting keys.
    "item_unlock_form": "unlock",
    "item_unlock": "unlock",
    "item_unlock_status": "unlock",
    "item_unlock_result": "unlock",
    "wordlist_crack_form": "unlock",
    "wordlist_crack_submit": "unlock",
    "wordlist_crack_status": "unlock",
    "wordlist_crack_review": "unlock",
    "wordlist_crack_confirm": "unlock",
    "auto_unlock_form": "unlock",
    "auto_unlock_confirm": "unlock",
    "auto_unlock_submit": "unlock",
    "auto_unlock_status": "unlock",
    "auto_unlock_result": "unlock",
    "item_extract_key_form": "unlock",
    "item_extract_key": "unlock",
    "item_extract_key_status": "unlock",
    "item_extract_key_result": "unlock",
    "extract_keys_bulk_form": "unlock",
    "extract_keys_bulk_confirm": "unlock",
    "extract_keys_bulk_submit": "unlock",
    "extract_keys_bulk_status": "unlock",
    "extract_keys_bulk_result": "unlock",
    "vault_page": "unlock",
    "vault_add": "unlock",
    "vault_revoke": "unlock",
    "vault_edit": "unlock",
    "vault_reveal": "unlock",
    "auto_unlock_history_page": "unlock",
    "auto_unlock_history_clear": "unlock",
    # Findings -- standalone, no tab strip.
    "findings_page": "findings",
    "findings_archive": "findings",
    "findings_unarchive": "findings",
    "findings_archive_all_zero": "findings",
    "findings_watch": "findings",
    "findings_unwatch": "findings",
    "findings_clear_all": "findings",
    "group_view_page": "findings",
    "group_view_clear": "findings",
    "group_view_graph": "findings",
    "findings_related": "findings",
    "staged_files_page": "findings",
    "staged_files_keep": "findings",
    "staged_files_reverify": "findings",
    "staged_files_archive": "findings",
    # About -- update mechanics + network transparency.
    "network_page": "about",
    "update_page": "about",
    "update_run": "about",
    # Settings -- standalone, no tab strip (same pattern as Findings).
    "settings_page": "settings",
}

# Named color palettes (uio-02) -- each id must have a matching pair of
# CSS token blocks in web/static/style.css, keyed by
# :root[data-palette="<id>"] (dark) and
# :root[data-palette="<id>"][data-theme="light"] (light). The "swatch"
# values here are only for the small preview dots on the Settings page --
# the real, authoritative colors live in style.css's CSS custom
# properties, not here.
PALETTES = [
    {
        "id": "archival",
        "name": "Archival",
        "description": "Paper and patina by day, ink and brass by night.",
        "swatch": {"bg": "#142324", "accent": "#f2c66d", "seal": "#a03628", "text": "#f8f6ef"},
    },
    {
        "id": "graphite",
        "name": "Graphite",
        "description": "Cool slate with brass accents.",
        "swatch": {"bg": "#0d1316", "accent": "#d3a94f", "seal": "#e2574a", "text": "#dce6e2"},
    },
    {
        "id": "terminal",
        "name": "Terminal",
        "description": "Amber with cyan details.",
        "swatch": {"bg": "#0b0906", "accent": "#ffb020", "seal": "#ff3b54", "text": "#efe4cc"},
    },
]

_STATUS_ENDPOINT_BY_KIND = {
    "find": "scan_status",
    "check-balances": "scan_balances_status",
    "unlock": "item_unlock_status",
    "extract-key": "item_extract_key_status",
    "wordlist-crack": "wordlist_crack_status",
}


def _job_status_endpoint(kind):
    """Every job kind not listed here shares the generic item_result status page -- true for scan-wallet-dat, crawl, fork-coins, find/match-seed-phrases, drive-scan, install-rclone, and credential-scan."""
    return _STATUS_ENDPOINT_BY_KIND.get(kind, "item_result")


def _split_lines(raw):
    """Splits textarea input into a list of non-blank, non-comment lines."""
    if not raw:
        return []
    return [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]


def _remote_summaries():
    """
    [{"name", "status", "checkers", "tpslimit"}, ...] for every configured
    rclone remote -- status via remote_status()'s fast, local, per-remote
    check, checkers/tpslimit via get_mount_settings()'s effective (saved-or-
    default) values (gmc-03) so the settings form on /mounts always
    pre-fills with what a real mount would actually use, never a blank
    field. list_remotes() itself stays a bare name list (used as-is for the
    mount-point <select> and the already-exists check) -- everything else
    is layered on only where a template actually displays it.
    """
    summaries = []
    for name in list_remotes():
        settings = get_mount_settings(name)
        summaries.append({"name": name, "status": remote_status(name), "checkers": settings["checkers"], "tpslimit": settings["tpslimit"]})
    return summaries


def _mounts_with_log_tail(lines=15):
    """
    list_mounts(), with a log_tail added for any entry that isn't
    currently healthy -- surfaces the real rclone error (e.g. the
    Homebrew/FUSE incompatibility confirmed live this session) instead
    of a bare "ERROR" pill with no information. Skipped for healthy
    mounts -- no reason to read a log file nobody needs to see.
    """
    mounts = list_mounts()
    for mnt in mounts:
        mnt["log_tail"] = None
        if mnt["is_mounted"] or not mnt.get("log_path"):
            continue
        try:
            with open(mnt["log_path"]) as f:
                mnt["log_tail"] = "".join(f.readlines()[-lines:])
        except OSError:
            pass
    return mounts


def _known_bitcoin_addresses():
    """
    The "known accounts" set for confidence scoring -- Bitcoin findings
    with a real, nonzero balance, or explicitly watched. NOT every
    Bitcoin finding: _run_crawl_job already record_finding()s every
    single address a crawl discovers (co-spend/output partners included,
    regardless of balance) -- caught live, this meant every scored
    candidate was already "known" the instant its own discovery crawl
    finished, making scoring return nothing. A zero-balance address a
    crawl happened to touch isn't one of "our other accounts"; a real
    balance or an explicit watch is.
    """
    return [f["address"] for f in list_findings(include_archived=True) if f["coin"] == "Bitcoin" and (f.get("balance") or f.get("watched"))]


DEFAULT_CRAWL_GENERATIONS = 2
MAX_CRAWL_GENERATIONS = 5


def _clamp_generations(raw):
    """
    Hop-depth control for a Graph crawl -- a real, possibly slow live-
    network BFS, so this is clamped server-side (not just a UI dropdown)
    to [1, MAX_CRAWL_GENERATIONS] regardless of what a request sends.
    Missing/unparseable falls back to DEFAULT_CRAWL_GENERATIONS,
    matching exactly what every caller got before this control existed.
    """
    try:
        return max(1, min(MAX_CRAWL_GENERATIONS, int(raw)))
    except (TypeError, ValueError):
        return DEFAULT_CRAWL_GENERATIONS


def _stage_finding_source(source_path, coin, address, source_label, staged_already):
    """
    Auto-stages a finding's real backing file into DEFAULT_STAGING_DIR and
    records a web.staging_index.py entry for it, so the finding still has
    a local copy of its source if the original (an unplugged drive, an
    unmounted cloud folder) later disappears.

    Only called from the 3 job functions that pass a real source_path to
    record_finding() today (_run_scan_wallet_dat_job,
    _run_check_balances_job, _run_check_balances_selected_job) -- the
    other 3 record_finding() call sites (crawl, fork-coin check, quick
    lookup) are pure address-based discovery with no real file behind
    them and must never reach this function.

    :param staged_already: a set of source_path strings already staged
        THIS job run -- one real file can back many findings (every
        address a wallet.dat holds, or every coin/address a scan turns up
        for one file), and this dedups the (relatively expensive, full-
        file-read) hashing/copy work to once per distinct file per job.
        stage_and_index() is itself idempotent (content-hash-keyed), so
        skipping a repeat call here is an efficiency win, not a
        correctness requirement -- a second real call for the same file
        would resolve to the same staged_path anyway.
    """
    if not source_path or source_path in staged_already:
        return
    staged_already.add(source_path)
    if not Path(source_path).is_file():
        return
    stage_and_index(source_path, coin, address, source_label, staging_dir=DEFAULT_STAGING_DIR)


def _run_scan_wallet_dat_job(wallet_path, job_id):
    scan = scan_wallet_for_addresses(wallet_path)
    checked = check_addresses_balances(
        scan["addresses"],
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
    )
    significant = [r for r in checked["results"] if r.get("balance")]

    lines = [
        f"Encrypted key records: {scan['encrypted_key_count']}",
        f"Checked {len(checked['results'])} of {checked['total_available']} address(es).",
        f"{len(significant)} address(es) with a non-zero balance.",
    ]
    for entry in significant:
        lines.append(f"- {entry['address']}: {entry['balance']}")

    staged_already = set()
    for entry in checked["results"]:
        record_finding("Bitcoin", entry["address"], entry.get("balance"), source_path=wallet_path, source_label="scan_wallet_dat")
        _stage_finding_source(wallet_path, "Bitcoin", entry["address"], "scan_wallet_dat", staged_already)

    return {
        "report": "\n".join(lines),
        "encrypted_key_count": scan["encrypted_key_count"],
        "results": checked["results"],
    }


def _crawl_checkpoint_path(addresses, max_generations):
    """
    Stable per-(address-set, generations) path -- re-submitting the exact
    same crawl (same addresses, same hop count) resumes from where a
    prior, interrupted run left off, same idea as _find_checkpoint_path/
    _balance_checkpoint_path.
    """
    digest = hashlib.sha256("\n".join(sorted(addresses)).encode()).hexdigest()[:16]
    checkpoint_dir = DEFAULT_OUTPUT_ROOT / "crawl-checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    return str(checkpoint_dir / f"{digest}_gen{max_generations}.json")


def _run_crawl_job(addresses, max_generations=DEFAULT_CRAWL_GENERATIONS, job_id=None):
    """
    Writes the submitted addresses to a local temp file before calling
    load_seed_addresses -- reuses the CLI's exact file-or-literal contract
    instead of forwarding raw request data directly into it.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(addresses))
        temp_path = f.name

    edges = []
    try:
        seeds = load_seed_addresses(temp_path)
        results = crawl_wallet_cluster(
            seeds,
            max_generations=max_generations,
            edges_out=edges,
            checkpoint_path=_crawl_checkpoint_path(seeds, max_generations),
            progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
        )
    finally:
        Path(temp_path).unlink(missing_ok=True)

    for address, info in results.items():
        record_finding("Bitcoin", address, info.get("balance"), source_label="crawl_transaction_graph")
    record_crawl_run(seeds, results, edges=edges)

    return {"report": render_cluster_report(results), "results": results}


def _run_fork_coins_job(addresses):
    results = check_fork_coins_for_addresses(addresses)

    for address, coin_balances in results.items():
        for coin, balance in coin_balances.items():
            record_finding(coin, address, balance, source_label="check_fork_coins")

    return {"report": render_fork_coin_report(results), "results": results}


def _run_quick_lookup_job(coin, address):
    """
    Skips the whole file-scan pipeline: check ONE address on ONE coin
    directly, reusing tools/check_wallet_balances.py's own
    load_service()/_check_balance_with_retries() unmodified -- the same
    two calls check_wallet_balances() makes per address, just for one
    address instead of a whole file's worth.
    """
    service = load_service(coin)
    balance = _check_balance_with_retries(service, address)
    record_finding(coin, address, balance, source_label="quick_lookup")

    balance_str = "inconclusive (couldn't confirm)" if balance is None else str(balance)
    return {"report": f"{address} ({coin}): {balance_str}"}


def _run_find_seed_phrases_job(target_path):
    """
    Strips phrase text before it ever enters the job registry -- stricter
    than the CLI's own "never printed" rule, since a job result lives in
    server memory rendered into a browser tab rather than a local file only
    the same user can read.
    """
    path = Path(target_path)
    if path.is_dir():
        raw_results = scan_directory(str(path))
    else:
        with open(path, "r", errors="ignore") as f:
            text = f.read()
        candidates = find_candidate_phrases(text)
        raw_results = {str(path): candidates} if candidates else {}

    counts = {file_path: len(candidates) for file_path, candidates in raw_results.items()}
    total = sum(counts.values())

    lines = [f"Found {total} candidate phrase(s) across {len(counts)} file(s)."]
    for file_path, count in counts.items():
        lines.append(f"- {file_path}: {count} candidate(s)")

    return {"report": "\n".join(lines), "counts": counts}


def _flatten_password_candidates(candidates_by_file):
    """
    Flattens job.result["candidates"] (a {file_path: [candidate dict, ...]}
    dict, see tools/find_password_candidates.find_candidate_lines()) into
    one ordered [(file_path, candidate), ...] list -- the exact order
    password_scan_review.html numbers its per-candidate confirm checkboxes
    in (see the template), so a submitted checkbox index always resolves
    back to the same candidate here in password_scan_confirm().
    """
    flat = []
    for file_path, file_candidates in candidates_by_file.items():
        for candidate in file_candidates:
            flat.append((file_path, candidate))
    return flat


def _password_scan_candidate_hash(file_path, candidate):
    """
    Deterministic content hash of a candidate's full source -- the file it
    came from, where in it, and what actually matched -- used to build each
    vault entry's "note-scan-{hash-prefix}" name (pns-02).

    Deliberately keyed on every field that identifies *this exact*
    candidate (not just the file): re-scanning the same unchanged file
    reproduces byte-identical input here, so the same candidate always
    hashes to the same name and re-confirming it is a safe no-op rather
    than a duplicate vault entry. Different files, different lines, or
    different matched values all change the input, so two distinct
    candidates -- even two on the same line -- can never collide onto the
    same name and silently overwrite each other.
    """
    source = "\x00".join(
        [
            file_path,
            str(candidate["line_number"]),
            candidate["match_type"],
            candidate["detail"],
            candidate["matched_value"],
        ]
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _run_find_password_candidates_job(target_path):
    """
    Best-effort heuristic scan for password/credential-shaped text in
    ordinary notes/text files -- see tools/find_password_candidates.py's
    module docstring for why this has a real, non-zero, measured false-
    positive rate (no structural/checksum validator exists for this
    domain, unlike address or seed-phrase matching).

    Unlike _run_find_seed_phrases_job just above, this job's result DOES
    keep the matched line/value text -- these are candidates for a human
    to review on the password-scan review page (password_scan_review.html),
    not private-key material stripped before it ever reaches the job
    registry. The design discussion's asymmetric-stakes analysis is why:
    a false-positive password candidate is a free, local, silent no-op
    (an extra vault entry that fails to unlock anything) if it's ever
    ingested, never a false "you found money" moment the way a bad address
    match would be -- and pns-01 (this story) exists specifically to show
    the user real candidates/volume before pns-02 wires any of this into
    the vault.

    This function must NEVER call record_finding() or add_vault_entry() or
    write to findings.db or any vault store -- its output is candidates to
    look at, never something that could be mistaken for a recovered
    balance or a saved credential.
    """
    path = Path(target_path)
    if path.is_dir():
        raw_results = scan_directory_for_password_candidates(str(path))
    else:
        with open(path, "r", errors="ignore") as f:
            text = f.read()
        candidates = find_candidate_lines(text)
        raw_results = {str(path): candidates} if candidates else {}

    counts = {file_path: len(candidates) for file_path, candidates in raw_results.items()}
    total = sum(counts.values())

    lines = [f"Found {total} candidate(s) across {len(counts)} file(s)."]
    for file_path, count in counts.items():
        lines.append(f"- {file_path}: {count} candidate(s)")

    return {"report": "\n".join(lines), "counts": counts, "candidates": raw_results}


def _run_match_seed_phrases_job(phrases_file):
    phrases = load_phrases_from_file(phrases_file)
    results = match_phrases(phrases)
    return {"report": render_match_report(results), "phrase_count": len(phrases)}


def _match_vault_label(stdout, vault_pairs):
    """
    Ephemeral, in-memory-only comparison against the vault values resolved
    for this run -- never persisted, matching the once-only-secret result
    discipline. Lets the once-only result page say "this was your saved
    'password-1'" without us keeping any password/match history on disk.
    """
    for name, value in vault_pairs or []:
        if value and value in stdout:
            return name
    return None


def _run_btcrecover_unlock_job(wallet_path, candidates_path, allow_online=False, vault_pairs=None):
    try:
        result = run_unlock(wallet_path, candidates_path, allow_online=allow_online)
    finally:
        Path(candidates_path).unlink(missing_ok=True)
    return {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "returncode": result.returncode,
        "vault_label": _match_vault_label(result.stdout, vault_pairs),
    }


def _parse_wordlist_crack_result(stdout):
    """
    rtpc-01: unlike _match_vault_label above (which cross-references a
    small, already-in-memory set of known vault values), an uploaded
    wordlist's contents are never read back into this app -- the real
    password (if any) is parsed straight out of BTCRecover's own stdout,
    in the exact "Password found: '<password>'" line format
    tools/unlock_wallet.py's own test suite already asserts
    (test_run_unlock_finds_password_in_public_test_fixture).

    :return: the found password, or None if no match was reported.
    """
    for line in stdout.splitlines():
        line = line.rstrip("\r\n")
        if line.startswith("Password found: '") and line.endswith("'"):
            return line[len("Password found: '") : -1]
    return None


def _run_wordlist_crack_job(wallet_path, candidates_path, allow_online=False, wordlist_filename=None):
    """
    rtpc-01: the fifth job in this app dispatched secret=True (after
    unlock, auto-unlock, extract-key, bulk-extract-key) -- see
    web/jobs.py's run_job()/consume_job_result() docstrings for the
    once-only-read contract this relies on. Calls tools/unlock_wallet.
    run_unlock() completely unmodified (offline gate included) with the
    uploaded wordlist file as candidates_path, exactly like
    _run_btcrecover_unlock_job above does for a vault-built one -- this
    is the only thing that differs: where the candidates file came from.

    candidates_path is the user's own uploaded wordlist -- it may be full
    of their real remembered password patterns. Its contents are never
    read or logged here; the file itself is deleted below whether
    run_unlock finds a match, finds nothing, or raises (including the
    offline gate's own RuntimeError).

    :param wordlist_filename: rtpc-02 -- the *original* uploaded filename
        (candidates_path is a temp path, not this), carried through into
        the result purely as provenance metadata for a later "Add to
        vault" confirm (see wordlist_crack_confirm()). None for existing
        callers that don't pass it -- optional, not required to run a crack.
    """
    try:
        result = run_unlock(wallet_path, candidates_path, allow_online=allow_online)
    finally:
        Path(candidates_path).unlink(missing_ok=True)

    value = _parse_wordlist_crack_result(result.stdout)
    return {
        "wallet_path": wallet_path,
        "found": value is not None,
        "value": value,
        "wordlist_filename": wordlist_filename,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "returncode": result.returncode,
    }


def _format_job_started_at(started_at):
    """
    rtpc-02: UTC-ish ISO timestamp for a job's started_at (a raw
    time.time() float from web/jobs_store.py), used as the wordlist-crack
    confirm form's "found at" provenance field. Empty string for a
    missing/falsy value rather than raising -- this is best-effort
    metadata, not something that should ever block adding to the vault.
    """
    if not started_at:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_at))


def _wordlist_crack_vault_name(job_id):
    """
    Deterministic per-crack-result vault entry name, derived from the
    job_id already embedded in the review page's confirm form (see
    wordlist_crack_confirm()). Re-posting the same confirm form (a
    double-click, a retried request) always resolves to the same name --
    add_vault_entry's drop-then-enable is an upsert by name on both
    backends, so a repeat confirm overwrites the same entry rather than
    creating a second one. Same precedent as password_scan_confirm's
    note-scan-{hash} naming.
    """
    return f"wordlist-crack-{job_id[:12]}"


def _run_exodus_unlock_job(seed_seco_path, candidates_path, allow_online=False, vault_pairs=None):
    try:
        result = run_exodus_unlock(seed_seco_path, candidates_path, allow_online=allow_online)
    finally:
        Path(candidates_path).unlink(missing_ok=True)
    return {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "returncode": result.returncode,
        "vault_label": _match_vault_label(result.stdout, vault_pairs),
    }


def _known_wallet_paths():
    """Every distinct, still-existing source_path recorded on a finding --
    the "known wallet files" set for a batch auto-unlock run. Archived
    findings are included: archived means "reviewed," not "not a real
    wallet file."""
    paths = {f["source_path"] for f in list_findings(include_archived=True) if f.get("source_path")}
    return sorted(p for p in paths if Path(p).is_file())


def _parse_pair_params(raw_values):
    """
    bpk-02: splits each "<wallet_path>\\t<address>" value (the encoding
    findings.js's "Extract keys selected" button and extract_keys_bulk.
    html's own hidden fields both use) into a (wallet_path, address)
    tuple. Any malformed value (no tab, an empty half) is silently
    dropped -- same "stale/malformed input just doesn't survive scoping"
    discipline auto_unlock_form/_submit already apply to a lone
    wallet_path.
    """
    pairs = []
    for raw in raw_values:
        wallet_path, sep, address = raw.partition("\t")
        wallet_path = wallet_path.strip()
        address = address.strip()
        if sep and wallet_path and address:
            pairs.append((wallet_path, address))
    return pairs


def _extractable_pairs():
    """
    bpk-02: every (wallet_path, address) pair the credential-status cache
    currently knows has a structurally extractable ("key") private key --
    the real candidate set for bulk extraction, re-read live on every call
    (credential_status_index() is already documented as cheap to read in
    full each time). Plays the same role for extract_keys_bulk_form()/
    extract_keys_bulk_submit() that _known_wallet_paths() plays for
    auto_unlock_form()/auto_unlock_submit() -- both routes re-derive from
    this rather than ever trusting a request's own claimed eligibility.
    """
    pairs = set()
    for wallet_path, wallet_scan in credential_status_index().items():
        for address, key_type in wallet_scan.get("addresses", {}).items():
            if key_type == "key":
                pairs.add((wallet_path, address))
    return pairs


def _pairs_context(pairs):
    """[(wallet_path, address), ...] -> the list-of-dicts shape
    extract_keys_bulk.html actually renders, with a pre-joined "raw" tab-
    separated value for each pair's hidden <input name="pair"> -- keeps a
    literal tab character out of the Jinja template source itself."""
    return [{"wallet_path": wallet_path, "address": address, "raw": f"{wallet_path}\t{address}"} for wallet_path, address in pairs]


def _run_auto_unlock_job(allow_online=False, wallet_paths=None):
    """
    Batch unlock: every enabled vault entry tried against every known
    wallet file, in one job. Deliberately does NOT reuse
    _run_btcrecover_unlock_job/_run_exodus_unlock_job -- those each delete
    their own candidates file after one use, correct for a single-wallet
    job but wrong here, where the same candidates file (built once from
    every vault entry) must be reused across every wallet in the batch.
    Calls run_unlock/run_exodus_unlock directly instead, unmodified, and
    owns its own single cleanup after the whole loop -- same file-only-
    secrets discipline as item_unlock(), just batched.

    :param wallet_paths: optional -- restricts the run to exactly these
        wallets (the "Try unlock" action from a single Findings row)
        instead of every known wallet file.
    """
    wallet_paths = wallet_paths if wallet_paths is not None else _known_wallet_paths()
    vault_pairs = resolve_vault_entries_with_values([e["name"] for e in list_vault_entries()])

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(value for _, value in vault_pairs))
        candidates_path = f.name

    # {label: value} for the O(1) lookup below -- the actual matched
    # password is already resolved in vault_pairs at this point, it just
    # never used to reach the result. Consistent with the single-wallet
    # /item/unlock flow, which already shows a real matched value via its
    # raw stdout -- this brings the batch flow in line with that existing
    # precedent, not a new, less-conservative exposure.
    value_by_label = dict(vault_pairs)

    results = {}
    try:
        for i, wallet_path in enumerate(wallet_paths, start=1):
            runner = run_exodus_unlock if wallet_path.endswith(".seco") else run_unlock
            result = runner(wallet_path, candidates_path, allow_online=allow_online)
            label = _match_vault_label(result.stdout, vault_pairs)
            results[wallet_path] = {"vault_label": label, "value": value_by_label.get(label)}
    finally:
        Path(candidates_path).unlink(missing_ok=True)

    record_auto_unlock_run(results)
    return {"results": results}


def _run_bulk_extract_key_job(allow_online=False, pairs=None):
    """
    bpk-02: batch key extraction, mirroring _run_auto_unlock_job's
    per-item try/except discipline above -- but keyed by (wallet_path,
    address) pairs instead of wallet_path alone, since extraction is
    per-address. One wallet_path can legitimately produce several
    independent result rows, each its own full BDB leaf-page walk (see
    .pHive/epics/bulk-private-key-extraction/docs/design-discussion.md's
    cost finding: extracting several addresses out of one wallet file is
    NOT cheaper than the original credential-status scan just because the
    cache already knows the candidate list -- it's up to N full-file
    passes instead of the scan's one). Deliberately does not deduplicate
    same-wallet pairs -- every distinct (wallet_path, address) is a real,
    separate extraction that must run.

    Catches broadly (not narrowly RuntimeError) per pair -- same
    discipline credential_scan_cache.scan_and_record_wallet already uses
    for its own per-item try/except: a wallet file that vanished from disk
    since the scan raises OSError, not RuntimeError, and must not abort
    the rest of the batch either. A real per-pair failure (ckey record,
    address no longer found, offline-gate refusal, vanished file) is
    recorded as that row's own error and the loop continues.

    :param pairs: [(wallet_path, address), ...] -- already re-derived and
        filtered server-side in extract_keys_bulk_submit() before this job
        ever starts; this function trusts its caller completely, same as
        _run_auto_unlock_job trusts its own wallet_paths argument.
    :return: {"results": {(wallet_path, address): {"wif": str|None, "error": str|None}}} --
        not {wallet_path: value} like auto-unlock's, since one wallet_path
        can legitimately produce several rows here.
    """
    results = {}
    for wallet_path, address in pairs or []:
        try:
            wif = extract_wif_for_address(wallet_path, address, allow_online=allow_online)
        except Exception as e:
            results[(wallet_path, address)] = {"wif": None, "error": str(e)}
            continue
        results[(wallet_path, address)] = {"wif": wif, "error": None}
        # Only ever a timestamp -- never the wif itself -- per
        # mark_address_extracted's own "metadata only" discipline.
        mark_address_extracted(wallet_path, address)
    return {"results": results}


def _run_install_rclone_job(job_id):
    return install_rclone(progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message))


def _run_connect_remote_job(job_id, remote_name, kind, client_id, client_secret, scope):
    return create_remote(
        remote_name,
        kind=kind,
        client_id=client_id,
        client_secret=client_secret,
        scope=scope,
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
    )


def _run_update_remote_credentials_job(job_id, remote_name, client_id, client_secret):
    return update_remote_credentials(
        remote_name,
        client_id,
        client_secret,
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
    )


def _run_test_mount_job(remote_name):
    return test_mount(remote_name)


def _run_drive_scan_job(output_dir, query, job_id):
    """
    Reuses tools/scan_google_drive.py's exact OAuth + direct-Drive-API-to-
    disk functions -- no reimplementation. Runs in a background job because
    get_drive_service() can open a real local browser window for one-time
    OAuth consent, which would otherwise block the request thread.
    """
    service = get_drive_service()
    manifest = scan_drive_for_wallets(
        service,
        output_dir,
        query=query,
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
    )

    lines = [f"Downloaded {len(manifest)} candidate file(s) to {output_dir}."]
    for entry in manifest:
        lines.append(f"- {entry['name']} -> {entry['local_path']}")
    lines.append(f"Scan {output_dir} next (from the home page) to check balances and everything else.")

    return {"report": "\n".join(lines), "manifest": manifest, "output_dir": output_dir}


def _run_gmail_connect_job(client_id, client_secret, job_id):
    """
    Reuses tools/scan_gmail.py's exact vault-bound OAuth flow -- no
    reimplementation. Runs in a background job because it can open a real
    local browser window for one-time OAuth consent, which would
    otherwise block the request thread.
    """
    return bind_gmail_account(
        client_id, client_secret, progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message)
    )


def _run_gmail_scan_job(output_dir, queries, job_id):
    results = scan_gmail_for_wallet_clues(
        output_dir,
        queries=queries,
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
    )
    report = f"{len(results)} matching email(s) found. Results (and any wallet-like attachments) saved to {output_dir}."
    return {"report": report, "results": results, "output_dir": output_dir}


def _find_checkpoint_path(output_dir):
    return str(Path(output_dir) / "checks" / "scan_checkpoint.db")


def _mount_health_check_for(target_path):
    """
    sse-05: returns a callable () -> bool that re-checks web/mounts.py's
    is_mounted() for whichever tracked mount target_path lives under, or
    None if target_path isn't under any currently-tracked mount point at
    all. Callers (search_for_wallets/check_wallet_balances, threaded
    through here via run_pipeline.find()/check_balances()) must treat
    None as "skip the health check entirely" -- that's what makes a
    local, non-mounted target's scan loop pay zero added overhead: it
    never calls is_mounted(), not even once, let alone periodically.

    is_mounted() itself takes a remote_name, not a path (see
    web/mounts.py) -- list_mounts() is what maps a mount_point back to
    its remote_name, so that lookup happens once, here, at dispatch time,
    rather than on every periodic check.
    """
    if not target_path:
        return None

    target = Path(target_path).resolve()
    for entry in list_mounts():
        mount_point = Path(entry["mount_point"]).resolve()
        if target == mount_point or mount_point in target.parents:
            remote_name = entry["remote_name"]
            return lambda: is_mounted(remote_name)
    return None


def _job_checkpoint_paths(job):
    """
    Every checkpoint file a pause/resume action for this job should touch.
    A "find" job wraps two sequential stages in one job (search, then
    analyze -- see run_pipeline.find()), each with its own sibling
    checkpoint file. Only whichever stage is actually running has a
    checkpoint file that exists on disk at any given moment: search's own
    file is deleted the instant it finishes cleanly, and analyze's
    sibling file doesn't exist until analyze itself starts -- so touching
    both here (request_pause_for/clear_pause_for are no-ops against a
    path that doesn't exist yet) is always safe and always reaches
    whichever one is real. "check-balances" jobs wrap exactly one stage,
    so just their own recorded checkpoint_path.

    :return: [] for a job with no checkpoint_path at all (every job kind
        this story doesn't cover -- unlock, crawl, drive-scan, ...; and
        the checkpoint-less check-balances-selected variant).
    """
    checkpoint_path = job.get("checkpoint_path")
    if not checkpoint_path:
        return []
    paths = [checkpoint_path]
    if job.get("kind") == "find":
        paths.append(str(Path(checkpoint_path).parent / "analyze_checkpoint.db"))
    return paths


def _interrupted_balance_checks():
    """
    Same idea as _interrupted_scans() but for the balance-check stage --
    every balance_checkpoint.db left behind by a check that never
    finished. Resuming is a POST to /scans/view/check-balances with the
    same output_dir, same route the "Check balances" button already uses.

    A raw sqlite COUNT(*) against CheckpointStore's own schema (sse-02) --
    only confirmed (non-None) balances are ever recorded as completed
    units there (see tools.check_wallet_balances._checkpoint_unit_id), so
    this count is already exactly "addresses confirmed so far", no
    per-row balance parsing needed.
    """
    if not DEFAULT_OUTPUT_ROOT.is_dir():
        return []
    interrupted = []
    for checkpoint_path in DEFAULT_OUTPUT_ROOT.glob("*/checks/balance_checkpoint.db"):
        try:
            conn = sqlite3.connect(str(checkpoint_path))
            confirmed = conn.execute("SELECT COUNT(*) FROM completed_units").fetchone()[0]
            conn.close()
        except sqlite3.Error:
            continue
        output_dir = str(checkpoint_path.parent.parent)
        interrupted.append({"output_dir": output_dir, "addresses_confirmed_so_far": confirmed})
    return interrupted


def _index_context():
    """Shared render context for the scan page (index.html) -- factored out so start_scan_mounts()'s error paths don't have to duplicate every kwarg index() passes."""
    findings = list_findings()
    return {
        "targets": list_targets(),
        "volumes": list_mounted_volumes(),
        "findings_count": len(findings),
        "findings_needs_review_count": sum(1 for f in findings if f["balance"] != 0.0),
        "scan_index_count": count_scanned_files(),
        "interrupted_scans": _interrupted_scans(),
        "interrupted_balance_checks": _interrupted_balance_checks(),
        "mounted_drives": [m for m in list_mounts() if m["is_mounted"]],
    }


def _interrupted_scans():
    """
    Every scan_checkpoint.db left behind by a scan that never finished --
    app quit, update, crash, mid-walk -- across every scan this app has
    ever started. Surfaced on the scan page so resuming one is a click,
    not "remember the exact folder path and re-run scan yourself."
    _run_find_job resumes automatically (same input_dir -> same
    output_dir -> same checkpoint_path) the moment that same folder is
    scanned again -- this is purely the "so the user knows to" discovery
    layer on top of that.

    dirs_checked is a real sqlite COUNT (see tools.search_wallets), not a
    loaded-into-memory list -- a checkpoint for a real multi-hundred-
    thousand-directory drive must never require reading its entire
    completed-directories history into Python just to show a summary
    count. wallets_found_so_far counts lines in the sibling
    wallet_search_output.txt (search_for_wallets' real, durable output
    file) instead -- matches found are no longer duplicated into the
    checkpoint itself.
    """
    if not DEFAULT_OUTPUT_ROOT.is_dir():
        return []
    interrupted = []
    for checkpoint_path in DEFAULT_OUTPUT_ROOT.glob("*/checks/scan_checkpoint.db"):
        try:
            conn = sqlite3.connect(str(checkpoint_path))
            row = conn.execute("SELECT value FROM meta WHERE key = 'start_path'").fetchone()
            dirs_checked = conn.execute("SELECT COUNT(*) FROM completed_dirs").fetchone()[0]
            conn.close()
        except sqlite3.Error:
            continue
        start_path = row[0] if row else None
        if not start_path or not Path(start_path).is_dir():
            continue
        output_file = checkpoint_path.parent / "wallet_search_output.txt"
        wallets_found_so_far = 0
        if output_file.exists():
            with open(output_file) as f:
                wallets_found_so_far = sum(1 for line in f if line.strip())
        interrupted.append(
            {
                "input_dir": start_path,
                "dirs_checked": dirs_checked,
                "wallets_found_so_far": wallets_found_so_far,
            }
        )
    return interrupted


def _run_find_job(input_dir, job_id, index_db_path=None):
    """
    Stage 1 -- search + analyze + hidden-volume detection. Fast: no
    network calls (the walk itself can still take a long time against a
    huge mounted drive, which is what checkpoint_path is for). Deliberately
    does NOT run check_wallet_balances -- that's _run_check_balances_job, a
    separate job kicked off only once you've seen these results and
    decided it's worth the slow stage.

    :param index_db_path: see run_pipeline.find() -- None disables the
        content-hash dedup index, a path enables it.
    """
    output_dir = str(DEFAULT_OUTPUT_ROOT / Path(input_dir).name)
    Path(output_dir, "checks").mkdir(parents=True, exist_ok=True)

    # sse-05: only ever adds the kwarg when input_dir is genuinely under a
    # currently-tracked mount -- see _mount_health_check_for. Omitted
    # entirely (not passed as None) for a local, non-mounted input_dir, so
    # search_for_wallets' own default (skip the check entirely) applies
    # and any existing mock with the narrower pre-sse-05 signature keeps
    # working unchanged.
    find_kwargs = {}
    mount_health_check = _mount_health_check_for(input_dir)
    if mount_health_check is not None:
        find_kwargs["mount_health_check"] = mount_health_check

    # sse-06: walk_threads/processes are resolved fresh from
    # web.scan_settings at dispatch time -- "auto" mode (the default)
    # computes live from this machine's os.cpu_count() (see
    # get_auto_profile()), so this is a no-op change in behavior for
    # anyone who hasn't opened the settings page; a "custom" mode with a
    # saved override changes what this next job actually uses.
    summary = run_pipeline.find(
        input_dir,
        output_dir,
        index_db_path=index_db_path,
        checkpoint_path=_find_checkpoint_path(output_dir),
        walk_threads=resolve_search_walk_threads(),
        processes=resolve_analyze_processes(),
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
        excludes=[e["path"] for e in list_excludes()],
        **find_kwargs,
    )

    hidden_volumes = scan_for_hidden_volumes(
        input_dir,
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, f"Checking for hidden volumes: {message}"),
    )
    summary["hidden_volumes_report"] = render_hidden_volumes_report(hidden_volumes)

    # Durable, restart-proof copy of this exact summary -- web/jobs.py's
    # job registry is a plain in-memory dict, wiped on every app restart.
    # wallet_analysis.json (written by run_pipeline.find() itself) already
    # survives restarts; this is the missing piece: the computed summary
    # built from it, plus a discoverable index of which scans exist.
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    with open(Path(output_dir) / "find_summary.json", "w") as f:
        json.dump(summary, f)
    record_scan(input_dir, output_dir, summary["files_found"])

    return summary


def _balance_checkpoint_path(output_dir):
    return str(Path(output_dir) / "checks" / "balance_checkpoint.db")


def _run_check_balances_job(output_dir, job_id, target_path=None):
    """
    Stage 2 -- the slow part (real network calls). Requires _run_find_job
    to have already populated output_dir. checkpoint_path makes this
    resumable across a quit/update/crash the same way the scan stage is:
    addresses already confirmed a real balance don't get re-checked when
    this same output_dir's balance check is run again.

    global_max_workers/per_coin_max_concurrency are resolved fresh from
    web.scan_settings at dispatch time (sse-02) -- "auto" mode (the
    default) resolves to the exact same tuned constants used before these
    were settings at all, so this is a no-op for anyone who hasn't opened
    the settings page; a "custom" mode with a saved override changes what
    this next job actually uses.

    :param target_path: sse-05 -- the original scan's input_dir, when the
        caller has it (scan_check_balances does; scans_view_check_balances,
        with only output_dir known, does not and passes nothing), used to
        decide whether this check-balances run needs a periodic mount
        health check at all -- see _mount_health_check_for. output_dir
        itself is never a useful value here: it always lives under
        DEFAULT_OUTPUT_ROOT, never under a mount.
    """
    global_max_workers, per_coin_max_concurrency = resolve_check_balances_workers()

    check_balances_kwargs = {}
    mount_health_check = _mount_health_check_for(target_path)
    if mount_health_check is not None:
        check_balances_kwargs["mount_health_check"] = mount_health_check

    run_pipeline.check_balances(
        output_dir,
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
        checkpoint_path=_balance_checkpoint_path(output_dir),
        global_max_workers=global_max_workers,
        per_coin_max_concurrency=per_coin_max_concurrency,
        # ibc-01: fires the moment each address's balance is confirmed,
        # not just in the end-of-run pass below -- so a long run (100k+
        # addresses) shows up in the findings dashboard as it happens
        # instead of only after it fully completes. Additive/
        # redundant-by-design: record_finding() is an upsert, so the
        # end-of-run pass below calling it again for the same address is
        # harmless, not something to special-case away.
        finding_callback=lambda file_path, crypto_name, address, balance: record_finding(
            crypto_name, address, balance, source_path=file_path, source_label="scan"
        ),
        **check_balances_kwargs,
    )

    balances_path = Path(output_dir) / "checks" / "wallet_balances.json"
    balances = _read_json(balances_path)
    if balances:
        staged_already = set()
        for file_path, crypto_wallets in balances.items():
            for coin, addresses in crypto_wallets.items():
                for address, balance in addresses.items():
                    record_finding(coin, address, balance, source_path=file_path, source_label="scan")
                    _stage_finding_source(file_path, coin, address, "scan", staged_already)

    return {"output_dir": output_dir}


def _run_check_balances_selected_job(output_dir, selected_files, job_id, target_path=None):
    """
    Same finding-recording step as _run_check_balances_job, but scoped to
    a chosen subset of files -- and, critically, writing to an isolated
    location (output_dir/selections/<job_id>/), never
    output_dir/checks/wallet_balances.json. That path belongs to the
    whole-scan flow and may already hold real results for files outside
    this selection; overwriting it here would silently destroy them.

    No filter/relationship-graph stage (unlike run_pipeline.check_balances) --
    both are about correlating across the whole scan, which a hand-picked
    subset doesn't need, and skipping keeps a "just check these files" run
    fast.

    :param target_path: sse-05 -- see _run_check_balances_job's own
        docstring for this same parameter.
    """
    full_analysis = _read_json(Path(output_dir) / "checks" / "wallet_analysis.json") or {}
    subset = {path: full_analysis[path] for path in selected_files if path in full_analysis}

    selection_dir = Path(output_dir) / "selections" / job_id
    checks_dir = selection_dir / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)

    subset_input_path = checks_dir / "wallet_analysis.json"
    with open(subset_input_path, "w") as f:
        json.dump(subset, f)

    balances_path = checks_dir / "wallet_balances.json"
    global_max_workers, per_coin_max_concurrency = resolve_check_balances_workers()

    check_kwargs = {}
    mount_health_check = _mount_health_check_for(target_path)
    if mount_health_check is not None:
        check_kwargs["mount_health_check"] = mount_health_check

    check_wallet_balances(
        str(subset_input_path),
        str(balances_path),
        progress_callback=lambda current, total, message="": report_progress(job_id, current, total, message),
        global_max_workers=global_max_workers,
        per_coin_max_concurrency=per_coin_max_concurrency,
        # ibc-01: same additive/redundant-by-design early write as
        # _run_check_balances_job's own finding_callback above -- see its
        # comment for why calling record_finding() twice for the same
        # address (once here, once in the end-of-run pass below) is safe.
        finding_callback=lambda file_path, crypto_name, address, balance: record_finding(
            crypto_name, address, balance, source_path=file_path, source_label="scan"
        ),
        **check_kwargs,
    )

    balances = _read_json(balances_path)
    if balances:
        staged_already = set()
        for file_path, crypto_wallets in balances.items():
            for coin, addresses in crypto_wallets.items():
                for address, balance in addresses.items():
                    record_finding(coin, address, balance, source_path=file_path, source_label="scan")
                    _stage_finding_source(file_path, coin, address, "scan", staged_already)

    return {"output_dir": str(selection_dir)}


def _read_json(path):
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return None


def _flatten_balance_dict(data):
    """
    balances/filtered are shaped {file: {coin: {address: balance}}} --
    m.table() (web/templates/_macros.html) needs a flat list of row dicts,
    not a 3-level-nested one. Caught live: rendering a real (non-empty)
    balances dict through the old unflattened template 500'd with
    "dict object has no element 0" -- table() indexed it like a list.
    """
    rows = []
    for file_path, coins in (data or {}).items():
        for coin, addresses in coins.items():
            for address, balance in addresses.items():
                rows.append({"file": file_path, "coin": coin, "address": address, "balance": balance})
    return rows


def _flatten_inconclusive_dict(data):
    """Same shape problem as _flatten_balance_dict, but inconclusive's leaves are address lists, not {address: balance}."""
    rows = []
    for file_path, coins in (data or {}).items():
        for coin, addresses in coins.items():
            for address in addresses:
                rows.append({"file": file_path, "coin": coin, "address": address})
    return rows


def _load_scan_results(output_dir):
    output_dir = Path(output_dir)
    checks_dir = output_dir / "checks"
    relationships_report_path = output_dir / "wallet_relationships.md"

    return {
        "balances": _flatten_balance_dict(_read_json(checks_dir / "wallet_balances.json")),
        "inconclusive": _flatten_inconclusive_dict(_read_json(checks_dir / "inconclusive_balances.json")),
        "filtered": _flatten_balance_dict(_read_json(output_dir / "filtered_wallets.json")),
        "relationships_report": relationships_report_path.read_text()
        if relationships_report_path.exists()
        else None,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Local web UI for coin-finder.")
    parser.add_argument(
        "--port",
        type=int,
        default=5050,
        help="Port to listen on (default: 5050 -- not 5000, which macOS's AirPlay Receiver "
        "occupies by default on most Macs, silently blocking the default Flask port).",
    )
    args = parser.parse_args()

    print(f"Starting coin-finder's local web UI at http://127.0.0.1:{args.port}")
    create_app().run(host="127.0.0.1", port=args.port, debug=False)
