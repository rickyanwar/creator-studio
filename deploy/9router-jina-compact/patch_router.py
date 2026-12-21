#!/usr/bin/env python3
"""Deterministic, anchored patcher for 9Router 0.6.3 /api/v1/web/fetch/route.js.

Adds compact Jina Reader formats ("facebook-compact-post",
"facebook-compact-grid", and "pinterest-image-grid") by patching only
functions j() and m() in webpack module 16514 while leaving provider
routing/fallback loop r() untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

PATCH_VERSION = "1.2.0"
PACKAGE_VERSION = "9router@0.6.3"

EXPECTED_ORIGINAL_SHA256 = "919f7d9595f1fd89991c9df29f0e75cde33e3a6f2466802ad88b1ceb0cc22e00"
PREVIOUS_PATCHED_SHA256 = "b124d26e2d5d4138a0ede2f426df5b53de6a4013a19ca20e607b8b3308f5237e"
EXPECTED_PATCHED_SHA256 = "47708892078518d954a28144994456e05f23fcfad6360f6ee66e6cba424cf51d"

_FORMAT_COND_J_120 = '"facebook-compact-post"===q||"facebook-compact-grid"===q||"pinterest-image-grid"===q'
_FORMAT_COND_J_110 = '"facebook-compact-post"===q||"facebook-compact-grid"===q'
_FORMAT_COND_M_120 = '"facebook-compact-post"===b||"facebook-compact-grid"===b||"pinterest-image-grid"===b'
_FORMAT_COND_M_110 = '"facebook-compact-post"===b||"facebook-compact-grid"===b'

HELPER_FILES = ("compact_jina.cjs", "compact_reader.js")

ANCHOR_J = (
    'async function j({url:a,format:b,maxCharacters:c,provider:f,providerConfig:g,credentials:h,log:i}){'
    'if(!a||"string"!=typeof a)return{success:!1,status:400,error:"url is required"};'
    'if(!f)return{success:!1,status:400,error:"provider is required"};'
    'let q=b||"markdown",r="firecrawl"===f?e.A.fetchConfig.formats:g?.formats;'
    'if(Array.isArray(r)&&r.length&&!r.includes(q))return{success:!1,status:d.gx.BAD_REQUEST,error:`Unsupported format for ${f}. Supported: ${r.join(", ")}`};'
    'let s=g?.timeoutMs||15e3,t=h?.apiKey||h?.key||h?.token||"",u=g?.costPerQuery??null,v=Date.now();'
    'try{'
    'if("firecrawl"===f)return await l({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
    'if("jina-reader"===f)return await m({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
    'if("tavily"===f)return await n({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
    'if("exa"===f)return await o({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
    'if("ollama"===f)return await p({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v,baseUrl:g?.baseUrl});'
    'if("tinyfish"===f)return await k({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v,baseUrl:g?.baseUrl});'
    'return{success:!1,status:400,error:`Unsupported provider: ${f}`}'
    '}catch(a){return i?.("fetch handler error:",a?.message||a),{success:!1,status:502,error:a?.message||"Internal fetch error"}}}'
)

ANCHOR_M = (
    'async function m({url:a,fmt:b,timeoutMs:c,apiKey:d,maxCharacters:e,costPerQuery:i,startedAt:j}){'
    'let k=Date.now(),l=await f("https://r.jina.ai/",{method:"POST",headers:{"content-type":"application/json","x-respond-with":b,...d?{authorization:`Bearer ${d}`}:{}},body:JSON.stringify({url:a})},c);'
    'if(!l.ok)return{success:!1,status:l.timeout?504:502,error:l.error};'
    'let n=Date.now()-k,o=await l.res.text();'
    'if(!l.res.ok)return{success:!1,status:l.res.status,error:o?.slice(0,500)||`Jina error: ${l.res.status}`};'
    'let p=g(o,e);'
    'return{success:!0,data:h({provider:"jina-reader",url:a,title:function(a){let b=String(a||""),c=b.match(/^\\s*Title:\\s*(.+)$/mi);if(c)return c[1].trim();let d=b.match(/^\\s*#\\s+(.+)$/m);return d?d[1].trim():null}(o),format:b,text:p,costUsd:i,responseMs:Date.now()-j,upstreamMs:n})}}'
)

ANCHOR_R_MARKER = '86139:(a,b,c)=>{"use strict";'
ANCHOR_R_FN = 'async function r(a,b,c,d,f){'

PATCHED_M = (
    'async function m({url:a,fmt:b,timeoutMs:c,apiKey:d,maxCharacters:e,costPerQuery:i,startedAt:j,providerSpecificData:t}){'
    f'let q={_FORMAT_COND_M_120}?_loadCompactJina():null;'
    'if(q){'
    'let k=q.buildCompactJinaRequest({url:a,format:b,apiKey:d});'
    'if(!k.ok)return{success:!1,status:400,error:k.error};'
    'let u=q.resolveCompactProxyConfig(t);'
    'if(!u.ok)return{success:!1,status:502,error:u.error};'
    'let v=_loadProxyAwareFetch();'
    'if("function"!=typeof v)return{success:!1,status:502,error:"proxyAwareFetch helper unavailable for compact Jina"};'
    'let l=Date.now(),s=await q.executeCompactFetch({proxyAwareFetch:v,upstreamUrl:k.upstreamUrl,fetchOptions:k.fetchOptions,timeoutMs:k.timeoutMs,proxyConfig:u.proxyConfig,apiKey:d});'
    'if(!s.ok)return{success:!1,status:s.timeout?504:502,error:s.error};'
    'let n=Date.now()-l,o=await s.res.text();'
    'if(!s.res.ok)return{success:!1,status:s.res.status,error:q.formatUpstreamHttpError({status:s.res.status,rawText:o,apiKey:d})};'
    'let p=q.parseCompactJinaResponse({rawText:o,format:b,apiKey:d});'
    'if(!p.ok)return{success:!1,status:p.status||422,error:p.error};'
    'let r=h({provider:"jina-reader",url:a,title:p.title,format:b,text:p.html,costUsd:i,responseMs:Date.now()-j,upstreamMs:n});'
    'return r.usage.tokens=p.tokens,{success:!0,data:r}'
    '}'
    'let k=Date.now(),l=await f("https://r.jina.ai/",{method:"POST",headers:{"content-type":"application/json","x-respond-with":b,...d?{authorization:`Bearer ${d}`}:{}},body:JSON.stringify({url:a})},c);'
    'if(!l.ok)return{success:!1,status:l.timeout?504:502,error:l.error};'
    'let n=Date.now()-k,o=await l.res.text();'
    'if(!l.res.ok)return{success:!1,status:l.res.status,error:o?.slice(0,500)||`Jina error: ${l.res.status}`};'
    'let p=g(o,e);'
    'return{success:!0,data:h({provider:"jina-reader",url:a,title:function(a){let b=String(a||""),c=b.match(/^\\s*Title:\\s*(.+)$/mi);if(c)return c[1].trim();let d=b.match(/^\\s*#\\s+(.+)$/m);return d?d[1].trim():null}(o),format:b,text:p,costUsd:i,responseMs:Date.now()-j,upstreamMs:n})}}'
)


class PatchError(RuntimeError):
    """Raised when preflight, hash, anchor, or I/O validation fails."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_patched_j(helper_path: str | None = None) -> str:
    if helper_path is None:
        helper_expr = 'require("node:path").join(__dirname,"compact_jina.cjs")'
    else:
        if not os.path.isabs(helper_path):
            raise PatchError(f"--helper-path must be an absolute path: {helper_path}")
        helper_expr = json.dumps(helper_path)

    return (
        f'let _scj;function _loadCompactJina(){{return _scj||(_scj=require({helper_expr}))}}'
        'function _loadProxyAwareFetch(){return c(39609)?.proxyAwareFetch}'
        'async function j({url:a,format:b,maxCharacters:c,provider:f,providerConfig:g,credentials:h,log:i}){'
        'if(!a||"string"!=typeof a)return{success:!1,status:400,error:"url is required"};'
        'if(!f)return{success:!1,status:400,error:"provider is required"};'
        'let q=b||"markdown",r="firecrawl"===f?e.A.fetchConfig.formats:g?.formats,'
        f'w="jina-reader"===f&&({_FORMAT_COND_J_120});'
        'if(!w&&Array.isArray(r)&&r.length&&!r.includes(q))return{success:!1,status:d.gx.BAD_REQUEST,error:`Unsupported format for ${f}. Supported: ${r.join(", ")}`};'
        'let s=g?.timeoutMs||15e3,t=h?.apiKey||h?.key||h?.token||"",u=g?.costPerQuery??null,v=Date.now();'
        'try{'
        'if(w){let b=_loadCompactJina().validateCompactTarget(a,q);if(!b.ok)return{success:!1,status:d.gx.BAD_REQUEST,error:b.error}}'
        'if("firecrawl"===f)return await l({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
        'if("jina-reader"===f)return await m({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v,providerSpecificData:w?h?.providerSpecificData:void 0});'
        'if("tavily"===f)return await n({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
        'if("exa"===f)return await o({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v});'
        'if("ollama"===f)return await p({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v,baseUrl:g?.baseUrl});'
        'if("tinyfish"===f)return await k({url:a,fmt:q,timeoutMs:s,apiKey:t,maxCharacters:c,costPerQuery:u,startedAt:v,baseUrl:g?.baseUrl});'
        'return{success:!1,status:400,error:`Unsupported provider: ${f}`}'
        '}catch(a){return i?.("fetch handler error:",a?.message||a),{success:!1,status:502,error:a?.message||"Internal fetch error"}}}'
    )


def _derive_v110(text_120: str, cond_120: str, cond_110: str) -> str:
    """Derive the 1.1.0 patched function string from the 1.2.0 string."""
    if text_120.count(cond_120) != 1:
        raise PatchError("Internal error: 1.2.0 format condition count mismatch")
    return text_120.replace(cond_120, cond_110, 1)


def _assert_not_readonly_fixture(path: Path) -> None:
    resolved = path.resolve()
    if resolved.parent.name == "router-fixture":
        raise PatchError(f"Refusing to modify read-only fixture path: {resolved}")


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _write_backup_exclusive(backup_path: Path, data: bytes) -> None:
    _assert_not_readonly_fixture(backup_path)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise PatchError(f"Backup path already exists (refusing overwrite): {backup_path}") from exc
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def compute_patched_content(raw_bytes: bytes, helper_path: str | None = None) -> dict:
    """Validate input bytes and compute patched route.js content without writing."""
    actual_sha = sha256_bytes(raw_bytes)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError("Target route.js is not valid UTF-8") from exc

    patched_j = build_patched_j(helper_path)

    # Check already-patched state first (idempotency).
    if helper_path is None and actual_sha == EXPECTED_PATCHED_SHA256:
        return {
            "status": "already_patched",
            "original_sha256": EXPECTED_ORIGINAL_SHA256,
            "current_sha256": actual_sha,
            "patched_sha256": EXPECTED_PATCHED_SHA256,
            "patched_bytes": raw_bytes,
        }

    if helper_path is not None and text.count(patched_j) == 1 and text.count(PATCHED_M) == 1 and text.count(ANCHOR_J) == 0 and text.count(ANCHOR_M) == 0:
        reverted = text.replace(patched_j, ANCHOR_J).replace(PATCHED_M, ANCHOR_M)
        if sha256_bytes(reverted.encode("utf-8")) == EXPECTED_ORIGINAL_SHA256:
            return {
                "status": "already_patched",
                "original_sha256": EXPECTED_ORIGINAL_SHA256,
                "current_sha256": actual_sha,
                "patched_sha256": actual_sha,
                "patched_bytes": raw_bytes,
            }

    upgraded_from: str | None = None
    original_bytes = raw_bytes
    work_text = text
    work_sha = actual_sha

    if helper_path is None and actual_sha == PREVIOUS_PATCHED_SHA256:
        prev_patched_j = _derive_v110(patched_j, _FORMAT_COND_J_120, _FORMAT_COND_J_110)
        prev_patched_m = _derive_v110(PATCHED_M, _FORMAT_COND_M_120, _FORMAT_COND_M_110)
        if text.count(prev_patched_j) != 1 or text.count(prev_patched_m) != 1:
            raise PatchError("1.1.0 anchor mismatch while rebuilding original route.js")
        rebuilt_text = text.replace(prev_patched_j, ANCHOR_J, 1).replace(prev_patched_m, ANCHOR_M, 1)
        rebuilt_bytes = rebuilt_text.encode("utf-8")
        rebuilt_sha = sha256_bytes(rebuilt_bytes)
        if rebuilt_sha != EXPECTED_ORIGINAL_SHA256:
            raise PatchError(
                f"Rebuilt original SHA256 {rebuilt_sha} does not match expected {EXPECTED_ORIGINAL_SHA256}"
            )
        upgraded_from = "1.1.0"
        original_bytes = rebuilt_bytes
        work_text = rebuilt_text
        work_sha = rebuilt_sha
    elif actual_sha != EXPECTED_ORIGINAL_SHA256:
        raise PatchError(
            f"Unknown route.js SHA256 {actual_sha} (expected original {EXPECTED_ORIGINAL_SHA256})"
        )

    for label, anchor in (("j()", ANCHOR_J), ("m()", ANCHOR_M), ("module 86139", ANCHOR_R_MARKER), ("r()", ANCHOR_R_FN)):
        count = work_text.count(anchor)
        if count != 1:
            raise PatchError(f"Anchor {label} count mismatch: expected 1, found {count}")

    patched = work_text.replace(ANCHOR_J, patched_j, 1).replace(ANCHOR_M, PATCHED_M, 1)

    if patched.count(patched_j) != 1 or patched.count(PATCHED_M) != 1:
        raise PatchError("Post-patch verification failed: patched function count != 1")
    if patched.count(ANCHOR_J) != 0 or patched.count(ANCHOR_M) != 0:
        raise PatchError("Post-patch verification failed: original anchor still present")

    # Confirm module 86139 (which holds r()) is byte-for-byte untouched.
    if work_text.split(ANCHOR_R_MARKER, 1)[1] != patched.split(ANCHOR_R_MARKER, 1)[1]:
        raise PatchError("Post-patch verification failed: module 86139 (r) changed unexpectedly")

    patched_bytes = patched.encode("utf-8")
    patched_sha = sha256_bytes(patched_bytes)
    if helper_path is None and patched_sha != EXPECTED_PATCHED_SHA256:
        raise PatchError(
            f"Unexpected patched SHA256 {patched_sha} (expected {EXPECTED_PATCHED_SHA256})"
        )

    result = {
        "status": "patched",
        "original_sha256": work_sha,
        "current_sha256": actual_sha,
        "patched_sha256": patched_sha,
        "patched_bytes": patched_bytes,
        "original_bytes": original_bytes,
    }
    if upgraded_from is not None:
        result["upgraded_from"] = upgraded_from
    return result


def _copy_helpers_to(dest_dir: Path, source_dir: Path) -> list[str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in HELPER_FILES:
        src = source_dir / name
        if not src.is_file():
            raise PatchError(f"Missing helper file next to patch_router.py: {src}")
        dst = dest_dir / name
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
        copied.append(str(dst))
    return copied


def run_patch(args: argparse.Namespace) -> dict:
    script_dir = Path(__file__).resolve().parent
    target = Path(args.target)
    if not target.is_file():
        raise PatchError(f"Target file does not exist: {target}")

    if args.rollback:
        if not args.backup:
            raise PatchError("--rollback requires --backup")
        _assert_not_readonly_fixture(target)
        backup_path = Path(args.backup)
        if not backup_path.is_file():
            raise PatchError(f"Backup file does not exist: {backup_path}")
        backup_bytes = backup_path.read_bytes()
        backup_sha = sha256_bytes(backup_bytes)
        if backup_sha != EXPECTED_ORIGINAL_SHA256:
            raise PatchError(
                f"Backup SHA256 {backup_sha} does not match expected original {EXPECTED_ORIGINAL_SHA256}"
            )
        if not args.dry_run:
            _atomic_write_bytes(target, backup_bytes)
        return {
            "status": "would_rollback" if args.dry_run else "rolled_back",
            "patch_version": PATCH_VERSION,
            "package_version": PACKAGE_VERSION,
            "target": str(target),
            "backup": str(backup_path),
            "restored_sha256": backup_sha,
        }

    # Verify helpers exist before proceeding.
    for name in HELPER_FILES:
        if not (script_dir / name).is_file():
            raise PatchError(f"Required helper file missing: {script_dir / name}")

    raw_bytes = target.read_bytes()
    result = compute_patched_content(raw_bytes, helper_path=args.helper_path)

    report = {
        "status": result["status"],
        "patch_version": PATCH_VERSION,
        "package_version": PACKAGE_VERSION,
        "target": str(target),
        "original_sha256": result["original_sha256"],
        "current_sha256": result["current_sha256"],
        "patched_sha256": result["patched_sha256"],
        "helper_mode": "absolute" if args.helper_path else "adjacent",
        "dry_run": bool(args.dry_run or args.check),
    }
    if "upgraded_from" in result:
        report["upgraded_from"] = result["upgraded_from"]

    if args.dry_run or args.check:
        return report

    if args.output:
        out_path = Path(args.output)
        _assert_not_readonly_fixture(out_path)
        _atomic_write_bytes(out_path, result["patched_bytes"])
        report["output"] = str(out_path)
        if args.copy_helpers:
            report["helpers_copied"] = _copy_helpers_to(out_path.parent, script_dir)
        return report

    if args.in_place:
        _assert_not_readonly_fixture(target)
        if result["status"] == "patched":
            if args.backup:
                _write_backup_exclusive(Path(args.backup), result["original_bytes"])
                report["backup"] = str(args.backup)
            _atomic_write_bytes(target, result["patched_bytes"])
        if args.copy_helpers:
            report["helpers_copied"] = _copy_helpers_to(target.parent, script_dir)
        return report

    raise PatchError("Specify one of --dry-run, --check, --output PATH, or --in-place")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic anchored patcher for 9Router 0.6.3 web/fetch/route.js",
    )
    parser.add_argument("--target", required=True, help="Path to route.js to inspect or patch")
    parser.add_argument("--output", help="Write patched route.js to a separate output path")
    parser.add_argument("--in-place", action="store_true", help="Modify --target in place (never allowed on fixture)")
    parser.add_argument("--backup", help="Backup path for original route.js (used with --in-place or --rollback)")
    parser.add_argument("--dry-run", action="store_true", help="Validate hash/anchors and report without writing")
    parser.add_argument("--check", action="store_true", help="Preflight check (alias for read-only verification)")
    parser.add_argument("--copy-helpers", action="store_true", help="Copy compact_jina.cjs and compact_reader.js next to destination route.js")
    parser.add_argument("--helper-path", help="Optional absolute path to compact_jina.cjs instead of adjacent __dirname")
    parser.add_argument("--rollback", action="store_true", help="Restore --target from --backup after verifying original SHA256")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run_patch(args)
    except PatchError as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"[{report['status']}] patch_version={report['patch_version']} "
            f"target={report['target']} "
            f"sha256={report.get('patched_sha256') or report.get('restored_sha256')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
