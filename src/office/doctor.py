"""office doctor: verify the installation and name every known defect."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import tomllib
from pathlib import Path

import yaml

from office import adapters, claude_generations, closeout, config_repairs, db, db_lock, frontdoor, install, paths, read_scope, runtime_default, state, version
from office.result import Result
from office.storage import hooks as storage_hooks


def _visual_capture_status() -> tuple[str, bool]:
    """Verify the browser real visual captures launch, not just Playwright import (#651).

    The default headless browser is a separate chromium_headless_shell
    executable; chromium.executable_path can point to a different binary.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return ("visual capture: playwright missing (uv tool install 'auto-office[visual] @ git+https://github.com/Hikari9/auto-office'); "
                "visual gates report CAPTURE_BLOCKED", False)
    args: dict = {}
    try:
        from office import visual
        # Match capture's optional OFFICE_CHROME override, without hanging doctor.
        args = visual.launch_args()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**{**args, "timeout": 10000})
            browser.close()
    except Exception as error:
        reason = next((line for line in (closeout.clean_text(raw) for raw in str(error).splitlines()) if line),
                      type(error).__name__)[:240]
        if args.get("executable_path"):
            # The launch used this binary, so the playwright install command would not fix it.
            return (f"visual capture: Chrome at {args['executable_path']} cannot launch ({reason}); fix: check "
                    "that it runs, or set OFFICE_CHROME to a working Chrome binary", True)
        kind = "missing" if "Executable doesn't exist" in str(error) else "cannot launch"
        return (f"visual capture: Chromium headless shell {kind} ({reason}); {_playwright_fix_hint()}", True)
    return "visual capture: playwright and Chromium headless shell available", False


def _playwright_fix_hint() -> str:
    from office import visual
    return f"fix: {visual.playwright_install_command()}"


def _visual_review_enabled(config: dict | None) -> bool:
    """Visual review is enabled when some gear preset funds browser verification (#942).

    An unreadable config (None) fails closed: the launch failure counts.
    """
    if not isinstance(config, dict):
        return True
    presets = config.get("gear_presets") or {}
    if not isinstance(presets, dict):
        return True
    return any(isinstance(p, dict) and bool(p.get("funded_browser_verification")) for p in presets.values())


def _effective_config() -> dict | None:
    from office import config as cfg
    repo = paths.repo_identity()
    try:
        return cfg.resolve(repo[0] if repo else None)[0]
    except (ValueError, yaml.YAMLError, OSError):
        return None


def lock(threshold: float = 60.0, *, now: float | None = None) -> Result:
    """`office doctor --lock`: who holds the runs.db write lock and for how long. Read-only: no sweep, no migration.
    Exit 1 when a recorded holder has held the lock longer than `threshold` seconds."""
    res = Result()
    try:
        rep = db_lock.inspect(now=now)
    except sqlite3.Error as exc:
        res.add(f"runs.db write lock: could not be probed ({exc})")
        res.data = {"lock": "error", "error": str(exc), "threshold_seconds": threshold, "over_threshold": False}
        res.exit_code = 1
        return res
    held, holder = rep["held_seconds"], rep["holder"]
    over = held is not None and held > threshold
    if rep["lock"] == "missing":
        res.add(f"runs.db write lock: no database at {rep['database']}")
    elif rep["lock"] == "free":
        res.add(f"runs.db write lock: free ({rep['database']})")
    elif holder is not None:
        res.add(f"runs.db write lock: held for {held:.1f} s by pid {holder['pid']}: {holder['argv']}")
    else:
        res.add("runs.db write lock: held by a holder with no record; hold time unknown")
    if stale := rep["stale_record"]:
        res.add(f"stale holder record: pid {stale['pid']} ({stale['reason']}), not counted as held")
    if over:
        res.add(f"held longer than the {threshold:g} s threshold")
    res.data = {**rep, "threshold_seconds": threshold, "over_threshold": over}
    res.exit_code = 1 if over else 0
    return res


def doctor(fix: bool = False, probe_vision: bool = False, probe_route: str | None = None,
           run: dict | None = None) -> Result:
    if probe_route:
        return probe_route_record(probe_route, run=run)
    res = Result()
    problems = 0
    ver = version.current()
    res.add(f"office {ver} (exact identity: {'yes' if version.is_exact(ver) else 'NO'})")
    drift = version.install_drift()
    if drift is not None:
        at = f"{drift['source']} @ {drift['head']}" if drift["head"] else drift["source"]
        if drift["differ"]:
            problems += 1
            shown = ", ".join(drift["differ"][:3]) + (f" (+{len(drift['differ']) - 3} more)" if len(drift["differ"]) > 3 else "")
            res.add(f"install: STALE — {len(drift['differ'])} runtime file(s) differ from {at}: {shown}. "
                    "The version string cannot show this. Reinstall atomically with office update --no-pull "
                    "(runs pinned to this version pick up the new code)")
        else:
            res.add(f"install: matches its source {at}")
    from office import self_update
    if root := self_update._root_of(Path(sys.prefix)):
        res.add(f"install root: {root} (uv-built by office update; {self_update.ENTRY_NAME} on PATH is swapped in one rename)")
    if fix:
        res.lines.extend(install.install().lines)
    reg = frontdoor.registered(ver)
    if not reg:
        problems += 1
        res.add("runtime: this version is not registered for pinned runs (office install)")
    storage_problems, usable = storage_hooks.doctor(res)
    problems += storage_problems
    if not usable:
        res.add("database checks skipped: nothing below was verified")
        res.data = {"problems": problems}
        res.exit_code = 1
        return res
    con = db.connect()
    try:
        schema = con.execute("SELECT value FROM schema_meta WHERE key='office_schema'").fetchone()
        res.add(f"runs.db: {paths.runs_db()} ({db.describe(con)}, schema {schema[0] if schema else '?'})")
        missing = db.missing_columns(con)
        if missing:
            problems += 1
            res.add("schema: MISSING COLUMNS " + ", ".join(missing))
        else:
            res.add("schema: all columns present")
        rows = con.execute("SELECT id, office_version, phase FROM runs WHERE office_version IS NOT NULL "
                           "AND phase NOT IN ('closed','abandoned')").fetchall()
        pinned = {}
        for r in rows:
            pinned.setdefault(version.release_line(r["office_version"]), []).append(r["id"][:8])
        from office import config as cfg
        for r in rows:
            drift = cfg.config_drift(state.get_run(con, r["id"]))
            if drift:
                res.add(drift)
            routing_drift = cfg.routing_inputs_drift(state.get_run(con, r["id"]))
            if routing_drift:
                res.add(routing_drift)
        newest = frontdoor.installed_lines()[0]
        for line, ids in sorted(pinned.items(), key=lambda kv: version.release_key(kv[0])):
            ok = version.serves(line, ver) or frontdoor.newest_on_line(line)
            if not ok:
                problems += 1
            res.add(f"on {line}: {len(ids)} active run(s) {'ok' if ok else 'RUNTIME MISSING — install and register a ' + line + '.x runtime'}")
            if version.release_key(newest) > version.release_key(line):
                res.add(f"  {newest} is installed; upgrade with: " + "; ".join(f"office upgrade {i}" for i in ids))
    finally:
        con.close()
    res.add(f"new runs: Auto Office {runtime_default.new_runs_setting()}")
    ident = paths.repo_identity()
    if ident:
        from office import config as cfg
        top = ident[0]
        try:
            effective, _ = cfg.resolve(top)
        except ValueError as exc:
            res.add(f"config: invalid: {exc}")
            effective = {}
        setup = str((effective.get("worktree") or {}).get("setup") or "").strip()
        if (top / "pnpm-lock.yaml").is_file() and not setup:
            res.add("worktree setup: pnpm-lock.yaml found but worktree.setup is not set; new worktrees start without "
                    "node_modules. Add to .auto-office/config.yaml: worktree: {setup: \"pnpm install --offline "
                    "--frozen-lockfile || pnpm install --frozen-lockfile\"}"
                    + ("" if shutil.which("pnpm") else "; pnpm is not on PATH, install it first (e.g. "
                       "corepack enable pnpm, or brew install pnpm)"))
        missing = setup_tools_missing(setup)
        if missing:
            problems += 1
            res.add(f"worktree setup: `{setup}` runs under /bin/sh, but {', '.join(missing)} "
                    f"{'is' if len(missing) == 1 else 'are'} not on PATH; every new worktree's setup would exit 127 "
                    "(command not found). Install it or fix worktree.setup")
    for harness, path in install.CONFIG.items():
        path = path.expanduser()
        # Claude settings are checked even when the file is absent (the read rules are then
        # missing), but not when Claude itself is absent: office install skips it then too.
        if not path.exists() and (harness != "claude" or not path.parent.exists()):
            continue
        try:
            # An absent claude settings file is empty settings: the rules are missing.
            data = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            problems += 1
            res.add(f"{harness}: {path.name} is not valid JSON")
            continue
        if harness == "claude":
            lacking = read_scope.missing(data)
            if lacking:
                problems += 1
            total = len(read_scope.allow_rules())
            res.add(f"claude: reviewer read rules {total - len(lacking)}/{total} in permissions.allow"
                    + (" (office install; reviewers' context-mode cannot read Office state or global guidance without them)"
                       if lacking else " ok"))
            if not path.exists():
                continue
        managed = [h.get("command") for entries in (data.get("hooks") or {}).values() for e in entries
                   for h in (e.get("hooks") or []) if install.MARKER in (h.get("command") or "")]
        if not managed:
            res.add(f"{harness}: office hooks not installed (office install)")
            continue
        exe = install.hook_executable_of(managed[0])
        good = Path(exe).exists() or bool(shutil.which(exe))
        if not good:
            problems += 1
        res.add(f"{harness}: {len(managed)} office hook(s) -> {'ok' if good else 'binary missing: ' + exe}")
    for check in (config_repairs.gemini_legacy, config_repairs.hermes_hooks):
        lines, count = check(fix)
        res.lines.extend(lines)
        problems += count
    res.add("known gap: Codex tool.pre denial is unverified; Codex hooks stay warn-only and are not installed")
    res.lines.extend(codex_hook_warnings(ident[0] if ident else None))
    res.lines.extend(claude_import_warnings(ident[0] if ident else None))
    res.add("known gap: compact_advisor.sh was never wired to PostCompact; 3.1 keeps state durable in runs.db instead")
    all_adapters = adapters.load_all()
    for aid, a in sorted(all_adapters.items()):
        if a.get("office_profiles"):
            res.add(f"adapter {aid}: " + (f"installed {adapters.harness_version(a)}" if adapters.installed(a) else "not installed"))
    res.lines.extend(claude_generations.check(adapter=all_adapters.get("pi")))
    # A registry row never establishes adapter trust, sign-in or actual launchability.
    from office import cli_runtimes
    try:
        runtimes, saved = cli_runtimes.statuses()
        configured = sum(r["configured"] for r in runtimes)
        res.add(f"CLI runtime TSV: {cli_runtimes.location()} ("
                f"{'saved' if saved else 'bundled defaults; office harness sync to save'}, "
                f"{configured}/{len(runtimes)} configured)")
        for r in runtimes:
            if not r["configured"]:
                res.add(f"  {r['key']}: unconfigured (skill {r['skill']}, models {r['models']}, "
                        f"adapter {r['adapter']})")
    except (cli_runtimes.ManifestError, OSError) as exc:
        problems += 1
        res.add(f"CLI runtime TSV: invalid: {exc} (repair the TSV before office harness sync)")
    visual_status, visual_problem = _visual_capture_status()
    if visual_problem:
        config = _effective_config()
        if _visual_review_enabled(config):
            problems += 1
            if config is None:
                visual_status += " (config unreadable; visual review assumed enabled)"
        else:
            visual_status += " (visual review is not enabled; not a failure)"
    res.add(visual_status)
    con = db.connect()
    try:
        proofs = con.execute("SELECT harness, model, effort, result, proved_at FROM capability_proofs WHERE capability='vision' "
                             "ORDER BY proved_at DESC LIMIT 6").fetchall()
        if proofs:
            for p in proofs:
                res.add(f"vision proof {p['harness']}/{p['model']}@{p['effort']}: {p['result']} ({p['proved_at'][:10]})")
        else:
            res.add("vision proofs: none yet (the first visual gate probes; or office doctor --probe-vision)")
        res.lines.extend(stale_gemini_probe_lines(con))
        if probe_vision:
            res.lines.extend(_probe_all(con))
    finally:
        con.close()
    from office import hc, spotlight
    res.lines.extend(hc.doctor_lines())  # read-only; hc is optional and never a problem
    if fix and (written := spotlight.ensure()):
        res.add(f"spotlight: wrote {spotlight.MARKER} in {', '.join(map(str, written))}")
    if line := spotlight.doctor_line():
        res.add(line)  # a warning, not a problem: indexing slows the host, it never breaks a run
    errors = paths.state_home() / "hook-errors.jsonl"
    if errors.exists():
        n = sum(1 for _ in errors.open())
        res.add(f"hook errors logged: {n} ({errors})")
    res.data = {"problems": problems}
    res.next = "office doctor --fix" if problems and not fix else None
    res.exit_code = 1 if problems else 0
    return res


GEMINI_PROBED_MODELS = ("gemini-4-hydrogen", "gemini-helium", "gemini-4-neon")
_PROBED_ROLES = ("executor", "code_reviewer", "plan_reviewer", "visual_reviewer")


def stale_gemini_probe_lines(con) -> list[str]:
    """One line per allowed agy Hydrogen, Helium or Neon route whose last passing exact probe was recorded on an older agy.

    A probe key includes the harness version, so an agy upgrade silently orphans the pass; this names the route, the
    two versions and the exact re-probe command. A route counts as allowed under a user or shipped allow for any probed
    role. A route that never passed, or whose last pass is on the installed version, prints nothing."""
    from office import candidates, route_policy, route_probe
    sources = adapters.load_sources()
    adapter = (sources.get("agy") or (None,))[0]
    if not adapter or not adapters.installed(adapter):
        return []
    version = adapters.route_version("agy", adapter, sources)
    if not version or version == "unknown":
        return []
    policies = candidates.current_user_policies()
    lines = []
    for row in candidates.catalog_rows():
        if row.get("invocation_harness") != "agy" or row.get("model_id") not in GEMINI_PROBED_MODELS or not row.get("effort"):
            continue
        cand = {"harness": "agy", "harness_version": version, "model_id": row["model_id"],
                "invocation_model_id": row.get("invocation_model_id") or row["model_id"],
                "alias_resolved_to": row.get("alias_resolved_to"), "effort": row["effort"]}
        allowed = [role for role in _PROBED_ROLES if any(
            (state := route_policy.effective_role_state(cand, role, policies, size))["state"] == "allow"
            and state["source"] in ("user", "shipped") for size in (None, *route_policy.SIZES))]
        if not allowed:
            continue
        route = f"agy/{cand['model_id']}@{cand['effort']}"
        if stale := route_probe.stale_pass(con, cand, adapter):
            lines.append(f"stale probe {route} (allowed for {', '.join(allowed)}): last exact conformance pass on agy "
                         f"{stale['old']}, installed agy {stale['new']}; re-probe: office doctor --probe-route {route}")
        if "visual_reviewer" in allowed and (old := _stale_vision_version(con, cand, adapter)):
            lines.append(f"stale probe {route} vision proof (allowed for visual_reviewer): last pass on agy {old}, "
                         f"installed agy {version}; re-probe: office doctor --probe-vision")
    return lines


def _stale_vision_version(con, cand: dict, adapter: dict) -> str | None:
    """The older harness version of this route's last passing vision proof when none passed on the installed one."""
    from office import conformance
    if conformance.proof_status(con, cand, adapter, "vision") == "pass":
        return None
    row = con.execute("SELECT harness_version FROM capability_proofs WHERE capability='vision' AND harness=? AND model=? "
                      "AND effort=? AND result='pass' ORDER BY proved_at DESC LIMIT 1",
                      (cand["harness"], cand["invocation_model_id"], cand["effort"])).fetchone()
    old = row["harness_version"] if row else None
    return old if old and old != cand["harness_version"] else None


def probe_route_record(spec: str, *, run: dict | None = None) -> Result:
    """`office doctor --probe-route harness[@major]/model@effort`: one manual exact-route probe.

    Bound to `run` when one is given (the probe counts against its cap and records its
    plan version); otherwise an unbound manual probe with explicit NULL run fields.
    Uses quota like any harness launch and never grants trust or edits any route."""
    from office import candidates, route_policy, route_probe
    from office.config import resolve
    cand = route_probe.candidate_from_spec(spec)
    adapter = adapters.load_all()[cand["adapter_id"]]
    repo = paths.repo_identity()
    try:
        config = run.get("policy") if run else resolve(repo[0] if repo else None)[0]
    except ValueError as exc:
        return Result(lines=[f"probe {spec}: not run; config is invalid: {exc}"], exit_code=1)
    if adapters.installed(adapter):
        cand["quota"] = candidates.probe_quota(adapter)
    attempt_id = route_policy.new_attempt_id()
    con = db.connect()
    try:
        result = route_probe.ensure(con, run, cand, attempt_id=attempt_id,
                                    context={"origin": "manual", "reason": route_probe.MANUAL_REASON,
                                             "config": config})
    finally:
        con.close()
    res = Result()
    label = f"{cand['harness']}/{cand['model_id']}@{cand['effort']}"
    scope = f"run {run['id'][:8]}" if run else "no bound run"
    if isinstance(result, route_probe.Refused):
        res.add(f"probe {label}: refused ({result}); nothing was launched ({scope}, attempt {attempt_id})")
        res.data = {"probe": None, "refused": result.reason, "detail": result.detail, "attempt_id": attempt_id,
                    "allocation": result.allocation}
        res.exit_code = 1
        return res
    how = "cached record, no new launch" if result.get("cached") else "fresh probe"
    outcome = result["result"] + (f" ({result['reason_class']})" if result.get("reason_class") else "")
    res.add(f"probe {label}: {outcome} [{how}; {scope}; attempt {attempt_id}]")
    res.add(f"  fingerprint: {result['key'] if 'key' in result else route_probe.key(cand, adapter)}")
    if result.get("detail"):
        res.add(f"  {result['detail']}")
    res.add("  invocation conformance only: this is not adapter trust and says nothing about other efforts or models")
    res.data = {"probe": {k: v for k, v in result.items() if k != "settings"}, "attempt_id": attempt_id}
    res.exit_code = 0 if result["result"] == "pass" else 1
    return res


_CLAUDE_IMPORT = re.compile(r"(?<![\w`@/])@((?:~|\.{1,2}|/)?[\w.\-~/]*[\w.\-/][\w.\-~/]*)")


def claude_import_warnings(root: Path | None) -> list[str]:
    """Warn when the repo's CLAUDE.md, or a file it imports, has an `@` import that
    resolves outside the repo root. Claude Code opens every such session on an
    "Allow external CLAUDE.md file imports?" dialog that holds a Herdr launch.
    Office never answers it; the fix is the user's (approve it once in Claude, or
    move the import inside the repo)."""
    if not root:
        return []
    root = Path(root).resolve()
    start = root / "CLAUDE.md"
    if not start.is_file():
        return []
    outside: list[tuple[str, str]] = []
    seen: set[Path] = set()
    queue = [(start, 0)]
    while queue:
        f, depth = queue.pop()
        if f in seen or depth > 4:
            continue
        seen.add(f)
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        # Imports inside fenced code blocks and inline code are text, not imports.
        text = re.sub(r"```.*?```", "", text, flags=re.S)
        text = re.sub(r"`[^`\n]*`", "", text)
        for m in _CLAUDE_IMPORT.finditer(text):
            raw = m.group(1).rstrip(".,;:)")
            if not (raw.startswith(("~", ".", "/")) or "/" in raw or raw.lower().endswith(".md")):
                continue  # `@name` mentions are not file imports
            target = Path(os.path.expanduser(raw))
            target = (target if target.is_absolute() else f.parent / target).resolve()
            if target != root and root not in target.parents:
                outside.append((f.name if f == start else f.relative_to(root).as_posix(), raw))
            elif target.is_file():
                queue.append((target, depth + 1))
    if not outside:
        return []
    shown = ", ".join(f"{raw} (in {src})" for src, raw in outside[:3]) + (f" (+{len(outside) - 3} more)" if len(outside) > 3 else "")
    return [f"claude: CLAUDE.md imports outside the repo: {shown}. Every Herdr Claude launch here stops on Claude's "
            "'Allow external CLAUDE.md file imports?' dialog and falls back to headless. Office does not answer it: "
            "approve it once in Claude Code for this repo, or move the import inside the repo"]


def codex_hook_warnings(cwd: Path | None = None) -> list[str]:
    """Conservative preflight: hook hashes belong to Codex, not Office.

    Presence of trust entries does not prove the current handlers are trusted:
    moving a handler changes its positional key. Never approve or rewrite them.
    """
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    cfg_path = home / "config.toml"
    try:
        cfg = tomllib.loads(cfg_path.read_text()) if cfg_path.is_file() else {}
    except (OSError, ValueError):
        return [f"codex: cannot read hook configuration in {cfg_path}; check Codex startup manually"]
    if (cfg.get("features") or {}).get("hooks") is False:
        return []
    files = [home / "hooks.json"]
    if cwd:
        files.append(cwd / ".codex" / "hooks.json")
    # Enabled plugins can contribute hooks even with no user hooks.json.
    plugins = cfg.get("plugins") or {}
    for key, settings in plugins.items():
        if not isinstance(settings, dict) or settings.get("enabled") is not True:
            continue
        name, sep, market = key.partition("@")
        if sep and all(part and part not in (".", "..") and "/" not in part for part in (name, market)):
            files.extend((home / "plugins" / "cache" / market / name).glob("*/hooks/hooks.json"))
    configured = []
    for path in files:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            configured.append(f"{path} (unreadable)")
            continue
        if isinstance(data, dict) and data.get("hooks"):
            configured.append(str(path))
    if not configured:
        return []
    return ["codex: hook trust UNVERIFIED for " + ", ".join(configured) +
            "; new, changed or reordered hooks may block Herdr startup at 'Hooks need review'. "
            "Office cannot validate Codex's trusted_hash values. Open Codex in the dispatch directory and "
            "review or skip pending hooks before launching; office doctor --fix does not trust hooks"]


def _probe_all(con) -> list[str]:
    from office import candidates, conformance, routing, util
    from office.config import resolve
    config, _ = resolve(None)
    run_id = "doctor-" + util.new_run_id()
    sdir = paths.run_dir(run_id)
    sdir.mkdir(parents=True, exist_ok=True)
    now = util.now_iso()
    with db.transaction(con, run_id):
        con.execute("INSERT INTO runs(id, family_id, created_at, status, office_version, goal, phase, state_dir, policy_json, "
                    "gates_json, requirements_version, plan_version, routing_version, terminal_at, terminal_reason, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, run_id, now, "closed", version.current(), "office doctor --probe-vision", "closed", str(sdir),
                     util.dumps(config), "{}", 1, 0, 1, now, "maintenance probe", now))
    run = state.get_run(con, run_id)
    out = []
    all_adapters = adapters.load_all()
    cands, _ = candidates.build_candidates(con, "visual_reviewer", probe=False,
                                           family_floors=config.get("model_family_floors"), vision_probe=True)
    # Preferred routes first, plus any vision-probe routes so doctor --probe-vision never drops them past the cap (#1774).
    seed = candidates.role_policy(config, "visual_reviewer").get("preferred_seed")
    rank = {id(c): routing.preferred_rank(c, seed) for c in cands}
    cands.sort(key=lambda c: rank[id(c)] if rank[id(c)] is not None else len(seed or []))
    selected = list(cands[:6])
    seen = {id(c) for c in selected}
    for cand in cands[6:]:
        if "(vision-probe:" in str(cand.get("status_reason") or "") and id(cand) not in seen:
            selected.append(cand)
            seen.add(id(cand))
    for cand in selected:
        adapter = all_adapters[cand["adapter_id"]]
        cached = conformance.proof_status(con, cand, adapter, "vision")
        if cached:
            out.append(f"probe {routing.candidate_id(cand)}: {cached} (cached proof)")
            continue
        r = conformance.probe_vision(con, run, cand, adapter)
        out.append(f"probe {r['triple']}: {r['result']} ({r['detail']})")
    return out or ["no visual-capable routes installed"]


_SH_BUILTINS = {"cd", "export", "set", "unset", "test", "[", "true", "false", "echo", "printf", ":", ".", "source",
                "command", "exec", "eval", "if", "then", "else", "fi", "for", "do", "done", "while", "case", "esac",
                "exit", "return", "umask", "type", "hash", "env", "{", "}", "(", ")"}


def setup_tools_missing(setup: str) -> list[str]:
    """The programs a `worktree.setup` command starts that are not on PATH, where
    no `||` alternative covers them (#479: `pnpm install` with no pnpm exits 127
    in every new worktree, and the dispatch continues without dependencies)."""
    import re
    import shlex
    missing: list[str] = []
    for step in re.split(r"&&|;|\n", setup or ""):
        tools = []
        for alt in step.split("||"):
            try:
                words = shlex.split(alt.split("|")[0])
            except ValueError:
                return []
            words = [w for w in words if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w)]
            tools.append(words[0] if words else "")
        if any(not t or t in _SH_BUILTINS or "/" in t or "$" in t or shutil.which(t) for t in tools):
            continue
        missing += [t for t in dict.fromkeys(tools) if t not in missing]
    return missing
