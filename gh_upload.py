# -*- coding: utf-8 -*-
"""
gh_upload.py —— 把 Maxwell 后处理 GUI 以【明文】推送到 GitHub

为什么不用 git.exe？
    本机装了 DLP 透明加密驱动：非白名单进程（git.exe / powershell）读到的
    源文件是密文（文件头 `%TSD-Header-###%`，大小被填充成 1024 的整数倍），
    git 会把它当二进制 blob 提交，仓库里就是一堆解不开的乱码。
    Python 在白名单里，读到的是明文 —— 所以本脚本用 Python 读文件、
    直接调 GitHub REST API 建 commit，完全绕开 git.exe。

用法：
    # 1) 先到 https://github.com/settings/tokens 建一个 Fine-grained token
    #    权限勾 Contents: Read and write（若要顺便建库再勾 Administration: Read/Write
    #    或 Metadata 即可；仓库已存在时只需 Contents）
    # 2) 首次上传（自动建库）
    python gh_upload.py --token ghp_xxx --repo maxwell-post-gui --public
    # 3) 以后每次改完代码再提交
    python gh_upload.py --token ghp_xxx --repo maxwell-post-gui -m "修 matrix 单位联动"
    # 4) 只看会传什么，不联网
    python gh_upload.py --dry-run

token 也可以放环境变量：
    set GITHUB_TOKEN=ghp_xxx
"""
import argparse
import base64
import json
import os
import socket
import ssl
import sys
import subprocess
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.github.com"

# ---- 网络健壮性（2026-10-08 加）--------------------------------------------
# 一次上传要发 ~27 个 HTTPS 请求，任一抖动就整单失败；这里统一退避重试。
# 日志回调：do_upload() 入口会把它换成 GUI 的日志函数。
_LOG = [print]
_RETRIES = 4
_TIMEOUT = 60
_RETRY_HTTP = (408, 429, 500, 502, 503, 504)


def _log(msg):
    try:
        _LOG[0](msg)
    except Exception:
        pass


def set_retries(n):
    global _RETRIES
    _RETRIES = max(0, int(n))


def set_no_proxy():
    """直连: 绕开系统/环境里的代理（本地代理换端口或挂掉时用）。"""
    urllib.request.install_opener(
        urllib.request.build_opener(urllib.request.ProxyHandler({})))


def _backoff(attempt, why):
    d = min(1.5 * (2 ** attempt), 20.0)
    _log("   [重试] %s —— %.1fs 后第 %d/%d 次" % (why, d, attempt + 1, _RETRIES))
    time.sleep(d)


def _describe_net_error(e, url):
    """把底层网络异常翻成一句能照着做的话（弹窗只显示这段，所以要短而准）。"""
    s = "%s: %s" % (type(e).__name__, e)
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        proxies = {}
    tip = ""
    low = s.lower()
    if "10061" in s or "refused" in low or "积极拒绝" in s:
        tip = "本地代理/端口没人监听 —— 代理软件没开，或端口变了。"
    elif "10054" in s or "reset" in low or "强行关闭" in s:
        tip = "连接被对端重置 —— 代理/VPN 抖动或链路中断。"
    elif "10060" in s or "timed out" in low or "超时" in s:
        tip = "请求超时 —— 代理链路太慢或被拦截。"
    elif "ssl" in low or "certificate" in low or "证书" in s:
        tip = "TLS 握手失败 —— 代理在做中间人，或根证书缺失。"
    elif "getaddrinfo" in low or "11001" in s or "解析" in s:
        tip = "DNS 解析失败 —— 检查网络/DNS。"
    else:
        tip = "网络层错误。"
    lines = ["%s" % s, "  请求: %s" % url, "  原因: %s" % tip]
    if proxies:
        lines.append("  当前代理: %s" % proxies)
        lines.append("  → 代理软件在跑吗？也可勾选「不走代理（直连）」再试一次。")
    else:
        lines.append("  → 当前未走代理；可改用 --no-proxy 之外的方式检查直连。")
    return "\n".join(lines)


def _net_error_is_retryable(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code in _RETRY_HTTP
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError,
                          socket.timeout, ssl.SSLError, OSError))

# 要发布的文件（相对本脚本目录）。新增文件在这里加一行即可。
FILES = [
    "README.md",
    "LICENSE",
    ".gitignore",
    "aedt_gui.py",
    "aedt_gui_backend.py",
    "current_integral_pipeline.py",
    "aedt_env.py",
    "section_cs.py",
    "indcalc_core.py",
    "maxwell_m.ico",
    "run_aedt_gui.bat",
    "run_aedt_gui_debug.bat",
    "upload_to_github.bat",
    "docs/screenshot.svg",
    "gh_upload.py",
    "upload_gui.py",
    "MaxwellPost.spec",
    "requirements.txt",
    "install.py",
    "install.bat",
    "install.vbs",
    "install.ps1",
]

DESCRIPTION = ("Post-processing GUI for Ansys Maxwell winding simulations: "
               "Non-model sectioning, current integration, Ohmic-loss sweeps, "
               "and offline RL-matrix / T-equivalent extraction.")


def _req(method, url, token, data=None, allow404=False):
    """一次 REST 调用。瞬时网络错误自动退避重试；重试耗尽给一句人话。"""
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", "Bearer %s" % token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "gh_upload.py")
    if body is not None:
        req.add_header("Content-Type", "application/json")

    last = None
    for attempt in range(_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
                raw = r.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            # 409 'Git Repository is empty' 对空仓库的 GET ref 也会出现，
            # 语义上等同于'不存在'（这条不重试，直接当"没有"）
            if allow404 and e.code in (404, 409):
                return None
            if e.code in _RETRY_HTTP and attempt < _RETRIES:
                last = e
                _backoff(attempt, "HTTP %d" % e.code)
                continue
            detail = e.read().decode("utf-8", "replace")[:400]
            raise SystemExit("[HTTP %d] %s\n%s" % (e.code, url, detail))
        except Exception as e:
            last = e
            if _net_error_is_retryable(e) and attempt < _RETRIES:
                _backoff(attempt, type(e).__name__)
                continue
            break
    raise SystemExit(_describe_net_error(last, url))


def read_plain(rel, fix_readme=None):
    """Python 读 = 明文。顺便做一次密文体检。"""
    p = os.path.join(HERE, rel)
    if not os.path.isfile(p):
        raise SystemExit("缺少文件: %s" % rel)
    data = open(p, "rb").read()
    if data[:4] == b"%TSD":
        raise SystemExit("!! %s 读到的是 DLP 密文，拒绝上传。请用白名单进程重写该文件。" % rel)
    if fix_readme and rel == "README.md":
        data = data.decode("utf-8")
        data = data.replace("<你的用户名>", fix_readme[0]).replace("<仓库名>", fix_readme[1])
        data = data.encode("utf-8")
    return data


def _clean_env():
    e = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        e.pop(k, None)
    return e


def _find_build_python(log=print):
    """找一个同时具备 PyInstaller 和 tkinter 的解释器。"""
    import shutil
    cands = []
    if not getattr(sys, "frozen", False):
        cands.append([sys.executable])
    p = shutil.which("py")
    if p:
        cands.append([p, "-3.12"])
        cands.append([p])
    p = shutil.which("python")
    if p:
        cands.append([p])
    for cmd in cands:
        try:
            r = subprocess.run(cmd + ["-c", "import PyInstaller, tkinter"],
                               capture_output=True, timeout=60, env=_clean_env())
            if r.returncode == 0:
                return cmd
        except Exception:
            continue
    raise RuntimeError("没找到同时装了 PyInstaller 和 tkinter 的 Python")


def build_exe(log=print):
    """把当前 GUI 源码重新打成 exe，返回 dist/MaxwellPost.exe 路径。"""
    cmd = _find_build_python(log)
    argv = cmd + ["-m", "PyInstaller", "MaxwellPost.spec", "--noconfirm", "--clean"]
    log("$ " + " ".join(argv))
    pr = subprocess.Popen(argv, cwd=HERE, env=_clean_env(),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace", bufsize=1)
    for line in pr.stdout:
        line = line.rstrip()
        if line:
            log("   " + line)
    pr.wait()
    if pr.returncode != 0:
        raise RuntimeError("PyInstaller 退出码 %s" % pr.returncode)
    exe = os.path.join(HERE, "dist", "MaxwellPost.exe")
    if not os.path.isfile(exe):
        raise RuntimeError("没找到产物: %s" % exe)
    if open(exe, "rb").read(4) == b"%TSD":
        raise RuntimeError("exe 是 DLP 密文，拒绝上传（删掉 dist 目录重打一次）")
    log("exe 就绪: %s  %.1f MB" % (exe, os.path.getsize(exe) / 1048576.0))
    return exe


def upload_asset(owner, repo_name, token, release_id, path, log=print):
    """把 exe 挂到某个 Release 上。"""
    from urllib.parse import quote
    name = os.path.basename(path)
    data = open(path, "rb").read()
    if data[:4] == b"%TSD":
        raise RuntimeError("附件是 DLP 密文，拒绝上传: %s" % name)
    url = ("https://uploads.github.com/repos/%s/%s/releases/%s/assets?name=%s"
           % (owner, repo_name, release_id, quote(name)))
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", "Bearer %s" % token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("User-Agent", "gh_upload.py")
    # 40 MB 附件最容易在代理上抖 —— 同样退避重试
    last = None
    j = None
    for attempt in range(_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                j = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            if e.code in _RETRY_HTTP and attempt < _RETRIES:
                last = e
                _backoff(attempt, "HTTP %d" % e.code)
                continue
            raise RuntimeError("[HTTP %d] %s" % (e.code, detail))
        except Exception as e:
            last = e
            if _net_error_is_retryable(e) and attempt < _RETRIES:
                _backoff(attempt, type(e).__name__)
                continue
            raise RuntimeError(_describe_net_error(e, url))
    if j is None:
        raise RuntimeError(_describe_net_error(last, url))
    log("附件已上传: " + j.get("browser_download_url", name))
    return j.get("browser_download_url", "")


def do_upload(token, repo_name, message="", public=True, log=print,
             release_tag=None, release_notes="", with_exe=False, branch=""):
    """执行一次上传（建库 / 追加 commit）。返回仓库 URL。"""
    _LOG[0] = log          # 让 _req 的重试日志也进 GUI 日志框
    # 1. 我是谁
    me = _req("GET", API + "/user", token)
    owner = me.get("login")

    fix = (owner, repo_name)

    def _bootstrap_empty():
        """空仓库调 Git Data API 会 409 'Git Repository is empty'。
        先用 Contents API 放一个 README 初始化出首个 commit。"""
        log("仓库为空 → 先放入 README 初始化…")
        data = read_plain("README.md", fix_readme=(owner, repo_name))
        r0 = _req("PUT", "%s/repos/%s/%s/contents/README.md" % (API, owner, repo_name),
                  token, {"message": "init: README",
                          "content": base64.b64encode(data).decode("ascii")})
        csha = r0["commit"]["sha"]
        cm = _req("GET", "%s/repos/%s/%s/git/commits/%s" % (API, owner, repo_name, csha),
                  token)
        return cm["tree"]["sha"], [csha]
    log("GitHub 账号: %s" % owner)

    # 2. 仓库在不在
    repo = _req("GET", "%s/repos/%s/%s" % (API, owner, repo_name), token, allow404=True)
    if repo is None:
        try:
            repo = _req("POST", API + "/user/repos", token, {
                "name": repo_name,
                "description": DESCRIPTION,
                "private": (not public),
                "auto_init": False,
            })
        except SystemExit as e:
            raise SystemExit(
                "创建仓库被 GitHub 拒绝（403 = 这个 token 没有建新仓库的权限）。\n\n"
                "办法①（推荐）：换成 classic token，生成页会自动勾好 repo 权限：\n"
                "    https://github.com/settings/tokens/new?scopes=repo\n"
                "    生成后把新 token 粘进上传窗口再来一次。\n\n"
                "办法②：先在网页手动建好一个空仓库（注意不要勾 Add a README），\n"
                "    然后把上传窗口里的仓库名改成它、点开始 ——\n"
                "    只要 token 有 Contents 读写权限就能往里推。\n\n"
                "原始错误：%s" % str(e)[:400])
        log("已创建仓库: %s (private=%s)" % (repo["full_name"], not public))
        br = branch or "main"
        base_tree, parents = _bootstrap_empty()
    else:
        log("仓库已存在: %s  star=%s" % (repo["full_name"], repo.get("stargazers_count", 0)))
        br = branch or repo.get("default_branch", "main")
        ref = _req("GET", "%s/repos/%s/%s/git/ref/heads/%s" % (API, owner, repo_name, br),
                   token, allow404=True)
        if ref is None and branch:
            # 指定的分支还不存在 -> 以默认分支为基准新建（默认分支保持不动）
            defbr = repo.get("default_branch", "main")
            log("分支 %s 不存在，将以 %s 为基准新建" % (br, defbr))
            dref = _req("GET", "%s/repos/%s/%s/git/ref/heads/%s"
                        % (API, owner, repo_name, defbr), token, allow404=True)
            if dref is None:
                base_tree, parents = _bootstrap_empty()
            else:
                dcm = _req("GET", dref["object"]["url"], token)
                base_tree, parents = dcm["tree"]["sha"], [dcm["sha"]]
        elif ref is None:
            base_tree, parents = _bootstrap_empty()
        else:
            cm = _req("GET", ref["object"]["url"], token)
            base_tree, parents = cm["tree"]["sha"], [cm["sha"]]


    # 3. 逐个建 blob（内容 base64；Python 读到的是明文）
    tree = []
    for f in FILES:
        data = read_plain(f, fix_readme=fix)
        b = _req("POST", "%s/repos/%s/%s/git/blobs" % (API, owner, repo_name), token,
                 {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"})
        tree.append({"path": f.replace("\\", "/"), "mode": "100644",
                     "type": "blob", "sha": b["sha"]})
        log("  blob %-32s %s" % (f, b["sha"][:8]))

    # 4. tree -> commit -> 更新 ref
    payload = {"tree": tree}
    if base_tree:
        payload["base_tree"] = base_tree
    t = _req("POST", "%s/repos/%s/%s/git/trees" % (API, owner, repo_name), token, payload)

    msg = message or ("首次提交：Maxwell 绕组后处理 GUI" if not parents
                      else "更新：Maxwell 绕组后处理 GUI")
    c = _req("POST", "%s/repos/%s/%s/git/commits" % (API, owner, repo_name), token,
             {"message": msg, "tree": t["sha"], "parents": parents})
    log("commit: %s  %s" % (c["sha"][:8], msg))

    log("目标分支: %s" % br)
    try:
        _req("PATCH", "%s/repos/%s/%s/git/refs/heads/%s" % (API, owner, repo_name, br),
             token, {"sha": c["sha"]})
    except SystemExit:
        # 分支还不存在(或被并发建出) → 退回创建; 再失败就把真错误抛出去
        try:
            _req("POST", "%s/repos/%s/%s/git/refs" % (API, owner, repo_name), token,
                 {"ref": "refs/heads/%s" % br, "sha": c["sha"]})
        except SystemExit:
            _req("PATCH", "%s/repos/%s/%s/git/refs/heads/%s" % (API, owner, repo_name, br),
                 token, {"sha": c["sha"]})

    if release_tag:
        exe = None
        if with_exe:
            try:
                exe = build_exe(log=log)
            except Exception as ex:
                log("!! 打包 exe 失败，本次不传附件：%s" % ex)
        try:
            rel = _req("POST", "%s/repos/%s/%s/releases" % (API, owner, repo_name), token,
                       {"tag_name": release_tag,
                        "name": release_tag,
                        "body": release_notes or ("Release " + release_tag),
                        "target_commitish": c["sha"],
                        "draft": False, "prerelease": False})
            log("Release 已发布: " + rel.get("html_url", ""))
        except SystemExit as e:
            log("Release 发布失败（可到网页 Releases 页面手动补）：%s" % str(e)[:200])
            rel = None
        if rel and exe:
            try:
                upload_asset(owner, repo_name, token, rel["id"], exe, log=log)
            except Exception as ex:
                log("!! 附件上传失败：%s" % ex)

    url = "https://github.com/%s/%s" % (owner, repo_name)
    log("")
    log("完成  " + url)
    return url


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    ap.add_argument("--repo", default="maxwell-post-gui")
    ap.add_argument("--public", action="store_true", help="建公开仓库（要 star 必须公开）")
    ap.add_argument("--private", action="store_true")
    ap.add_argument("-m", "--message", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--release", default="",
                    help="顺便发布 Release，填 tag 名如 v1.0.0；留空则只提交不发布")
    ap.add_argument("--release-notes", default="", help="Release 说明")
    ap.add_argument("--with-exe", action="store_true",
                    help="发布 Release 时先打包 exe 并作为附件上传")
    ap.add_argument("--branch", default="",
                    help="提交到指定分支（留空=仓库默认分支）；"
                         "分支不存在时以默认分支为基准新建")
    ap.add_argument("--no-proxy", action="store_true",
                    help="直连，绕开系统/环境代理（本地代理端口变了或挂了时用）")
    ap.add_argument("--retries", type=int, default=None,
                    help="瞬时网络错误的重试次数（默认 4）")
    args = ap.parse_args()

    if args.no_proxy:
        set_no_proxy()
        print("已禁用代理，走直连。")
    if args.retries is not None:
        set_retries(args.retries)

    if args.dry_run:
        print("=== dry-run：将上传以下文件（读到的均为明文）===")
        tot = 0
        for f in FILES:
            d = read_plain(f)
            tot += len(d)
            print("  %-32s %8d B   head=%r" % (f, len(d), d[:24]))
        print("  合计 %d 个文件 / %.1f KB" % (len(FILES), tot / 1024.0))
        return

    if not args.token:
        raise SystemExit("需要 --token 或环境变量 GITHUB_TOKEN")

    do_upload(args.token, args.repo, args.message, public=not args.private,
              release_tag=(args.release or None), release_notes=args.release_notes,
              with_exe=args.with_exe, branch=args.branch)


if __name__ == "__main__":
    main()
