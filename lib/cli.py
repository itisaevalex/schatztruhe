"""
schatz CLI.

Subcommands:
  list          show key names (no values)
  has KEY       exit 0 if set, 1 if not — for agent scripts
  describe KEY  metadata + how-to-use, NO value
  add KEY       prompt for value, validate, save
  request KEY [reason]
                fire the popup channel (tmux / zenity / tty), paste, save
  remove KEY    delete
  reveal KEY reason
                escape hatch — print the raw value to stdout (audited)
  run -- cmd... exec cmd with the env file loaded
  import        sweep ~/.aws, ~/.honcho, ~/.pgpass, shell rcs; dry-run by default
  import --commit
                actually write the discovered keys
  test [KEY]    re-run the provider test against stored key(s); --all for all
  providers     list known providers and the env vars each owns
  audit         tail the recent audit log
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib import audit, importers, prompt, providers, store  # noqa: E402


# ---------- list / has / describe ----------

def cmd_list(args: argparse.Namespace) -> int:
    names = store.names()
    if not names:
        print("(empty — try `schatz import` or `schatz request <KEY>`)")
        return 0
    plist = providers.load_all()
    env_to_provider = {ev: p.name for p in plist.values() for ev in p.env_vars}
    for n in names:
        provider = env_to_provider.get(n, "")
        suffix = f"  ({provider})" if provider else ""
        print(f"  {n}{suffix}")
    return 0


def cmd_has(args: argparse.Namespace) -> int:
    return 0 if store.has(args.name) else 1


def cmd_describe(args: argparse.Namespace) -> int:
    name = args.name
    if not store.has(name):
        print(f"{name}: (not set) — `schatz request {name}` to add", file=sys.stderr)
        return 1
    meta = store.meta_for(name)
    provider = providers.find_for_env_var(name)
    print(f"{name}: set")
    if meta:
        for k in sorted(meta):
            print(f"  {k}: {meta[k]}")
    if provider:
        print(f"  provider: {provider.name}")
        if provider.signup_url:
            print(f"  signup:   {provider.signup_url}")
        print(f"  use:      os.environ['{name}'] in your code; "
              f"already loaded via ~/.bashrc")
        if provider.test_url:
            print(f"  test:     schatz test {name}")
    else:
        print(f"  use: os.environ['{name}']")
    print(f"  reveal: schatz reveal {name} '<reason>'  (audited; avoid)")
    return 0


# ---------- add / request / remove ----------

def cmd_add(args: argparse.Namespace) -> int:
    """Add a key by prompting once on this terminal (no popup)."""
    return _intake(args.name, args.reason or "manual add", channel="tty",
                   skip_test=args.skip_test)


def cmd_request(args: argparse.Namespace) -> int:
    """Add a key via the popup channel (tmux/zenity)."""
    return _intake(args.name, args.reason or "", channel=None,
                   skip_test=args.skip_test)


def _intake(name: str, reason: str, *, channel, skip_test: bool) -> int:
    if not store.is_valid_name(name):
        suggestion = store.normalize_name(name)
        print(f"invalid key name {name!r}", file=sys.stderr)
        if store.is_valid_name(suggestion):
            print(f"  try: schatz request {suggestion}", file=sys.stderr)
        return 2
    value = prompt.prompt_for_secret(name, reason, channel=channel)
    # LOW-1 (2026-05-31): a whitespace-only paste ("   ") is truthy in Python
    # but useless as a secret. Strip then re-check so we don't silently store
    # garbage.
    if value:
        value = value.strip()
    if not value:
        print("aborted (no value entered)", file=sys.stderr)
        return 1
    # Validate format if a provider knows this env var.
    provider = providers.find_for_env_var(name)
    if provider:
        ok, msg = provider.validate_format(value)
        if not ok:
            print(f"warning: {msg}", file=sys.stderr)
    store.put(name, value)
    audit.log("add", name=name, reason=reason, value_bytes=len(value),
              provider=(provider.name if provider else None))
    print(f"✓ stored {name} ({len(value)} bytes)")
    # Best-effort post-store test.
    if provider and not skip_test and provider.test_url:
        ok, msg = provider.test_key(value)
        print(f"  test: {'✓' if ok else '✗'} {msg}")
        store.set_meta(name, last_tested=_now_iso(),
                       last_test_ok=str(ok).lower())
        audit.log("test", name=name, provider=provider.name,
                  ok=ok, detail=msg[:200])
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    removed = store.remove(args.name)
    if removed:
        audit.log("remove", name=args.name)
        print(f"✓ removed {args.name}")
        return 0
    print(f"{args.name}: not set", file=sys.stderr)
    return 1


# ---------- reveal (escape hatch) ----------

def cmd_reveal(args: argparse.Namespace) -> int:
    name = args.name
    reason = " ".join(args.reason).strip() if args.reason else ""
    if not reason:
        print("error: `schatz reveal <KEY> <reason>` — reason is required",
              file=sys.stderr)
        return 2
    value = store.get(name)
    if value is None:
        print(f"{name}: not set", file=sys.stderr)
        return 1
    audit.log("reveal", name=name, reason=reason, value_bytes=len(value))
    sys.stdout.write(value)
    if sys.stdout.isatty():
        sys.stdout.write("\n")
    return 0


# ---------- run (env-injected subprocess) ----------

def cmd_run(args: argparse.Namespace) -> int:
    """Exec a command with every stored key loaded into its environment."""
    cmd = list(args.cmd or [])
    # argparse.REMAINDER keeps any leading `--` separator in the captured
    # args, so `schatz run -- env` arrives here as ['--', 'env']. Drop it
    # so we exec the actual command, not the literal `--`. Caught in smoke
    # test 2026-05-31.
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("usage: schatz run -- <command> [args...]", file=sys.stderr)
        return 2
    env = dict(os.environ)
    # Belt-and-braces: even if a reserved env var somehow slipped past put()'s
    # guard (e.g., a hand-edited env file), don't let it clobber the inherited
    # PATH / LD_PRELOAD / etc. on this exec. The store guard is the primary
    # defense; this is the secondary one.
    stored = {k: v for k, v in store.load().items()
              if k not in store.RESERVED_ENV_VARS}
    env.update(stored)
    audit.log("run", argv0=cmd[0], keys_loaded=len(stored))
    os.execvpe(cmd[0], cmd, env)
    return 1  # unreachable


# ---------- import ----------

def cmd_import(args: argparse.Namespace) -> int:
    include_env_dirs = []
    if args.env_dir:
        for d in args.env_dir:
            include_env_dirs.append(Path(d).expanduser().resolve())
    candidates = importers.discover(
        include_env_dirs=include_env_dirs or None,
        include_shell_rc=not args.no_shell_rc,
    )
    if not candidates:
        print("nothing to import — no recognized key locations found")
        return 0
    existing = set(store.names())
    will_skip = sum(1 for c in candidates if c.name in existing and not args.overwrite)
    print(f"discovered {len(candidates)} candidate(s):")
    for c in candidates:
        marker = " (skip — already set)" if c.name in existing and not args.overwrite else ""
        print(f"  {c.name}  ←  {c.source}")
        print(f"      value: {c.masked()}{marker}")
        if c.note:
            print(f"      note: {c.note}")
    if not args.commit:
        new_count = len(candidates) - will_skip
        print()
        print(f"dry-run: would write {new_count} new key(s); "
              f"would skip {will_skip} already-set.")
        print("re-run with --commit to apply.")
        return 0
    summary = importers.commit(candidates, overwrite=args.overwrite)
    print()
    print(f"✓ wrote {len(summary['written'])} key(s)")
    if summary["skipped"]:
        print(f"  skipped {len(summary['skipped'])} (already set, use --overwrite)")
    if summary["errored"]:
        print(f"  {len(summary['errored'])} error(s):")
        for name, err in summary["errored"]:
            print(f"    {name}: {err}")
    return 0 if not summary["errored"] else 1


# ---------- test ----------

def cmd_test(args: argparse.Namespace) -> int:
    targets: list[str]
    if args.all:
        targets = store.names()
    elif args.name:
        targets = [args.name]
    else:
        print("usage: schatz test <KEY> | --all", file=sys.stderr)
        return 2
    failures = 0
    for name in targets:
        value = store.get(name)
        if value is None:
            print(f"  {name}: not set")
            failures += 1
            continue
        provider = providers.find_for_env_var(name)
        if provider is None or not provider.test_url:
            print(f"  {name}: (no provider test declared)")
            continue
        ok, msg = provider.test_key(value)
        print(f"  {name}: {'✓' if ok else '✗'} {msg}")
        store.set_meta(name, last_tested=_now_iso(),
                       last_test_ok=str(ok).lower())
        audit.log("test", name=name, provider=provider.name,
                  ok=ok, detail=msg[:200])
        if not ok:
            failures += 1
    return 0 if failures == 0 else 1


# ---------- providers ----------

def cmd_providers(args: argparse.Namespace) -> int:
    for p in providers.load_all().values():
        env_vars = ", ".join(p.env_vars) or "(none)"
        print(f"  {p.name:<14} env: {env_vars}")
        if p.signup_url:
            print(f"  {'':<14} signup: {p.signup_url}")
        if p.test_url:
            print(f"  {'':<14} test:   {p.test_method} {p.test_url}")
    return 0


# ---------- audit ----------

def cmd_audit(args: argparse.Namespace) -> int:
    entries = audit.tail(n=args.n)
    if not entries:
        print("(audit log empty)")
        return 0
    for e in entries:
        ts = e.pop("ts", "")
        event = e.pop("event", "?")
        rest = " ".join(f"{k}={e[k]}" for k in sorted(e))
        print(f"  {ts}  {event:<14} {rest}")
    return 0


# ---------- parser ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="schatz")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list").set_defaults(func=cmd_list)

    p_has = sub.add_parser("has")
    p_has.add_argument("name")
    p_has.set_defaults(func=cmd_has)

    p_desc = sub.add_parser("describe")
    p_desc.add_argument("name")
    p_desc.set_defaults(func=cmd_describe)

    p_add = sub.add_parser("add", help="add a key by typing on this terminal")
    p_add.add_argument("name")
    p_add.add_argument("--reason", default="")
    p_add.add_argument("--skip-test", action="store_true")
    p_add.set_defaults(func=cmd_add)

    p_req = sub.add_parser("request", help="add a key via popup (tmux/zenity)")
    p_req.add_argument("name")
    p_req.add_argument("reason", nargs="?", default="")
    p_req.add_argument("--skip-test", action="store_true")
    p_req.set_defaults(func=cmd_request)

    p_rm = sub.add_parser("remove")
    p_rm.add_argument("name")
    p_rm.set_defaults(func=cmd_remove)

    p_rev = sub.add_parser("reveal", help="print raw value (audited)")
    p_rev.add_argument("name")
    p_rev.add_argument("reason", nargs="*")
    p_rev.set_defaults(func=cmd_reveal)

    p_run = sub.add_parser("run", help="exec a command with env loaded")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER,
                       help="command and args (prefix with -- to disambiguate)")
    p_run.set_defaults(func=cmd_run)

    p_imp = sub.add_parser("import")
    p_imp.add_argument("--commit", action="store_true",
                       help="actually write the discovered keys")
    p_imp.add_argument("--overwrite", action="store_true",
                       help="overwrite already-set keys instead of skipping")
    p_imp.add_argument("--no-shell-rc", action="store_true",
                       help="skip ~/.bashrc / ~/.zshrc sweep")
    p_imp.add_argument("--env-dir", action="append",
                       help="also sweep .env files under this dir (repeatable)")
    p_imp.set_defaults(func=cmd_import)

    p_test = sub.add_parser("test")
    p_test.add_argument("name", nargs="?")
    p_test.add_argument("--all", action="store_true")
    p_test.set_defaults(func=cmd_test)

    sub.add_parser("providers").set_defaults(func=cmd_providers)

    p_aud = sub.add_parser("audit")
    p_aud.add_argument("-n", type=int, default=50,
                       help="last N entries (default 50)")
    p_aud.set_defaults(func=cmd_audit)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


# Avoid a hard import of datetime in cmd_test/cmd_request when not needed.
def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    raise SystemExit(main())
