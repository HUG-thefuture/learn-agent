# -*- coding: utf-8 -*-
"""learn-agent Web 控制台（Flask）。

启动: python main.py serve  ->  http://127.0.0.1:7860
"""
import threading
import time
import uuid
import json

import requests
from flask import Flask, jsonify, render_template, request

from core.config import cfg, data_dir
from core.knowledge import kb
from core.llm import router, external_enabled
from core.workflow import Workflow
import pathlib
from modules.learning import LearningModule, CURRICULUM, _flatten
from modules.leetcode import list_problems, get_problem, check_solution, explain

app = Flask(__name__)

# 中文直接以 UTF-8 输出，不再转成 \uXXXX 转义（前端读起来一致，抓包/日志也可读）。
# 注意：这只是「展示层」优化；真正导致练习输出乱码的是 codecheck 子进程的 GBK 解码问题。
try:
    app.json.ensure_ascii = False
except Exception:
    app.config["JSON_AS_ASCII"] = False

# 后台任务表 {id: {"status","result","kind","desc","started"}}
JOBS = {}
_LOCK = threading.Lock()


def _train_step(label: str, fn, *a, **kw):
    """训练单步执行：某一步失败记录 error 继续下一步，报告不再整体丢失。"""
    try:
        return fn(*a, **kw)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "step": label}


def _spawn(kind, desc, **kw):
    job_id = time.strftime("%H%M%S") + "_" + uuid.uuid4().hex[:4]
    with _LOCK:
        JOBS[job_id] = {"id": job_id, "kind": kind, "desc": desc,
                        "status": "running", "result": None,
                        "progress": "排队中…", "progress_pct": 0,
                        "started": time.strftime("%H:%M:%S"),
                        "started_at": time.time()}

    def _report(text, pct=None):
        with _LOCK:
            j = JOBS.get(job_id)
            if j is not None and j["status"] == "running":
                j["progress"] = text
                if pct is not None:
                    j["progress_pct"] = pct

    def _run():
        router().set_cloud_first(kw.get("cloud_first"))  # 线程级云端优先覆盖
        router().set_progress(_report)                  # 线程级进度回调
        try:
            if kind == "task":
                res = Workflow(desc, kind="general", context=kw.get("context", ""),
                               quiet=False, log_fn=lambda s: _report(s)).run()
            elif kind == "solve":
                from modules.leetcode import solve
                res = solve(desc)
            elif kind == "learn":
                res = {"ok": True, "summary": LearningModule().learn(
                    kw.get("lang"), kw.get("topic") or None,
                    log_fn=lambda s: _report(s))}
            elif kind == "practice":
                res = LearningModule().practice(
                    kw["lang"], kw.get("topic") or None,
                    weak_only=bool(kw.get("weak_only")),
                    log_fn=lambda s: _report(s))
            elif kind == "smartreview":
                res = LearningModule().smart_review(
                    kw["lang"], log_fn=lambda s: _report(s))
            elif kind == "capstone":
                res = LearningModule().capstone(kw["lang"],
                                                log_fn=lambda s: _report(s))
            elif kind == "explain":
                res = {"ok": True, "summary": explain(desc)}
            elif kind == "followup":
                res = {"ok": True, "summary": kw["_fn"](kw["slug"], kw["q"])}
            elif kind == "train":
                # 复用统一的训练入口（与 CLI `python main.py train` 完全同一条管线），
                # 避免两处各写一份导致字段/精度不一致。
                from training.run_training import run as _train_run
                t0 = time.time()
                _report("步骤 1/3 数据蒸馏…（真实 ETA 见日志）", 10)
                rep = _train_run(skip_distill=bool(kw.get("skip_distill")),
                                 use_external=not kw.get("no_external", False),
                                 topics_limit=kw.get("topics", 5),
                                 log_fn=lambda s: _report(s),
                                 progress_fn=lambda text, pct: _report(text, pct))
                rep.setdefault("seconds", round(time.time() - t0, 1))
                # 完整报告进任务结果（不再剔除 distill；前端训练卡片本就完整展示）
                res = {"ok": all(not isinstance(v, dict) or not v.get("error")
                                 for k, v in rep.items()
                                 if k in ("distill", "knowledge", "model")),
                       "summary": json.dumps(rep, ensure_ascii=False, indent=2),
                       "report": rep}
                # 训练期间路由层的进度回调由 _train_run 内部逐阶段驱动
                _report("全部完成", 100)
            else:
                res = {"ok": False, "summary": "未知任务类型"}
        except Exception as e:
            res = {"ok": False, "summary": f"执行异常: {e}"}
        finally:
            router().set_cloud_first(None)  # 清除线程级覆盖
            router().set_progress(None)
        with _LOCK:
            JOBS[job_id]["status"] = "done"
            JOBS[job_id]["result"] = res
            JOBS[job_id]["elapsed"] = round(time.time() - JOBS[job_id]["started_at"], 1)
    threading.Thread(target=_run, daemon=True).start()
    return job_id


@app.route("/")
def index():
    return render_template("index.html")


# /api/status 会被页面多处调用（页头状态栏、首页数据卡等），而其中的
# ollama /api/tags 调用实测要 2 秒左右。给整个响应加一个短 TTL 缓存：
# 3 秒内的重复请求直接返回上次结果，避免每次进页面都卡 2 秒。
# TTL 取 3 秒：足够覆盖"一次页面加载里的多次调用"，又不至于让
# "代码已更新→重启"这类提示延迟太久。
_STATUS_CACHE = {"ts": 0.0, "data": None}
_STATUS_TTL = 3.0
_STATUS_LOCK = threading.Lock()   # 防止并发请求同时未命中、各自去等 2 秒的 ollama


@app.get("/api/status")
def status():
    import time as _time
    now = _time.time()
    if _STATUS_CACHE["data"] is not None and now - _STATUS_CACHE["ts"] < _STATUS_TTL:
        return jsonify(_STATUS_CACHE["data"])
    # 同一时刻只放一个请求去真正计算，其余等待结果（缓存击穿保护）。
    # 注意：计算必须整体在锁内 —— 之前只把"检查"放进锁里，计算留在锁外，
    # 结果并发请求仍然各自去等 2 秒的 ollama，锁形同虚设。
    with _STATUS_LOCK:
        now = _time.time()
        if _STATUS_CACHE["data"] is not None and now - _STATUS_CACHE["ts"] < _STATUS_TTL:
            return jsonify(_STATUS_CACHE["data"])
        try:
            models = [m["name"] for m in requests.get(
                cfg()["local_model"]["base_url"] + "/api/tags", timeout=3).json()["models"]]
        except Exception:
            models = []
        train_report = {}
        tr = data_dir() / "train_report.json"
        if tr.exists():
            import json
            try:
                train_report = json.loads(tr.read_text(encoding="utf-8"))
            except Exception:
                pass
        # 代码版本：显示正在跑的 build；磁盘代码已变则提示"重启后生效"
        build, build_stale = "?", False
        try:
            from core.version import fingerprint
            from core.runtime import read_state
            fp = fingerprint()
            st = read_state() or {}
            build = st.get("build") or fp["build"]
            build_stale = bool(st.get("build")) and st["build"] != fp["build"]
        except Exception:
            pass
        payload = dict(ollama=models, kb_docs=len(kb().docs),
                       curriculum={k: len(_flatten(v)) for k, v in CURRICULUM.items()},
                       languages_total=len(LearningModule().languages()),
                       train_report=train_report,
                       external_enabled=external_enabled(),
                       build=build, build_stale=build_stale)
        _STATUS_CACHE["ts"] = _time.time()
        _STATUS_CACHE["data"] = payload
    return jsonify(payload)


@app.get("/api/kb/stats")
def api_kb_stats():
    """知识库规模（轻量）：只返回文档数，不碰 ollama。

    首页数据卡只需要这个数字。/api/status 里的 ollama /api/tags 实测要 2 秒，
    首页若等它，知识库卡就要"加载中"两秒。这个接口 0.1 秒内返回。
    """
    return jsonify(kb_docs=len(kb().docs))


@app.get("/api/langs")
def api_langs():
    """各语言的执行能力：前端据此决定"可选语言 / 提示安装"。

    available=false 的语言仍可出题学习（读代码、看思路），
    但代码运行/判题会给出明确的安装指引，而不是静默失败。
    """
    from core.codecheck import available_langs, LANG_SPECS
    st = available_langs()
    return jsonify(langs=[
        {"key": k, "label": v["label"], "available": v["available"],
         "install": v["install"]}
        for k, v in st.items()
    ], runnable=[k for k, v in st.items() if v["available"]])


@app.get("/api/courses")
def api_courses():
    """学习课程目录树：按阶段分组，标注每课是否已学、有没有已生成的教程文件。

    供「语言学习」页侧边栏目录使用——点目录项直接跳转/查看对应教程，
    不用在任务列表里翻找。
    """
    lang = (request.args.get("lang") or "python").strip()
    try:
        lm = LearningModule()
        c = lm.curriculum(lang)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    learned = set(lm._load_progress().get(lang, {}).get("learned", []))
    langs_root = data_dir() / "languages" / lang

    # 建立「主题 -> 教程文件」映射：文件名是主题清洗后的形式（含空格转下划线等）
    def _norm(s: str) -> str:
        import re as _re
        return _re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(s)).strip("_").lower()

    files_by_norm = {}
    if langs_root.exists():
        for p in langs_root.rglob("*.md"):
            try:
                st = p.stat()
            except OSError:
                continue
            rel = str(p.relative_to(langs_root)).replace("\\", "/")
            files_by_norm[_norm(p.stem)] = {
                "file": rel,
                "mtime": time.strftime("%Y-%m-%d %H:%M",
                                       time.localtime(st.st_mtime)),
                "size": st.st_size,
            }

    stages = []
    done_n = total_n = 0
    for stage, topics in c.get("stages", {}).items():
        items = []
        for t in topics:
            total_n += 1
            is_learned = t in learned
            if is_learned:
                done_n += 1
            f = files_by_norm.get(_norm(t))
            items.append({"topic": t, "learned": is_learned,
                          "has_file": bool(f),
                          "file": (f or {}).get("file", ""),
                          "mtime": (f or {}).get("mtime", ""),
                          "size": (f or {}).get("size", 0)})
        stages.append({"stage": stage,
                       "done": sum(1 for i in items if i["learned"]),
                       "total": len(items), "items": items})

    # 目录外的自定义教程（custom 目录等），单独列一组，避免"生成了却看不到"
    known_files = {i["file"] for s in stages for i in s["items"] if i["file"]}
    extras = []
    for norm, f in files_by_norm.items():
        if f["file"] not in known_files:
            extras.append({"file": f["file"],
                           "name": f["file"].split("/")[-1][:-3],
                           "mtime": f["mtime"], "size": f["size"]})
    extras.sort(key=lambda x: x["mtime"], reverse=True)

    return jsonify(lang=lang, name=c.get("name", lang),
                   goal=c.get("goal", ""),
                   runner=c.get("runner"),
                   done=done_n, total=total_n,
                   pct=round(done_n / total_n * 100, 1) if total_n else 0,
                   next_topic=lm.next_topic(lang),
                   stages=stages, extras=extras)


@app.get("/api/path")
def api_path():
    lang = request.args.get("lang", "python")
    try:
        return jsonify(path=LearningModule().path(lang))
    except ValueError as e:
        return jsonify(error=str(e)), 400


@app.post("/api/chat")
def chat():
    body = request.get_json(force=True)
    msg, model = body.get("message", ""), body.get("model", "learn-agent")
    try:
        r = requests.post(cfg()["local_model"]["base_url"] + "/api/chat", json={
            "model": model, "stream": False, "think": False,
            "messages": [{"role": "system", "content":
                          "你是 learn-agent 编程学习助手，回答用中文，先结论后细节。"},
                         {"role": "user", "content": msg}],
            "options": {"temperature": 0.3, "num_ctx": 8192}}, timeout=300)
        r.raise_for_status()
        return jsonify(reply=r.json()["message"]["content"])
    except Exception:
        from core.llm import router
        try:
            return jsonify(reply=router().ask(msg), note="经路由降级")
        except Exception as e:
            return jsonify(reply=f"模型不可用: {e}"), 502


@app.post("/api/task")
def api_task():
    body = request.get_json(force=True)
    desc = (body.get("desc") or "").strip()
    if not desc:
        return jsonify(error="desc 必填"), 400
    return jsonify(job=_spawn("task", desc))


@app.post("/api/solve")
def api_solve():
    body = request.get_json(force=True)
    slug = (body.get("slug") or "").strip()
    if not slug:
        return jsonify(error="slug 必填"), 400
    return jsonify(job=_spawn("solve", slug, cloud_first=body.get("cloud_first")))


@app.post("/api/learn")
def api_learn():
    body = request.get_json(force=True)
    lang, topic = body.get("lang"), (body.get("topic") or "").strip()
    if lang not in LearningModule().languages():
        return jsonify(error="lang 无效"), 400
    kind = "capstone" if body.get("capstone") else "learn"
    label = f"进阶实战 {lang}" if body.get("capstone") else \
        (f"学习 {lang}:{topic}" if topic else f"引导学习 {lang}(下一课)")
    return jsonify(job=_spawn(kind, label, lang=lang, topic=topic,
                              cloud_first=body.get("cloud_first")))


@app.get("/api/job/<job_id>")
def job(job_id):
    with _LOCK:
        j = JOBS.get(job_id)
        return jsonify(j or {"error": "not found"}), (200 if j else 404)


@app.get("/api/jobs")
def jobs():
    with _LOCK:
        return jsonify(list(JOBS.values())[::-1][:20])


@app.get("/api/kb")
def api_kb():
    q = request.args.get("q", "")
    full = request.args.get("full") == "1"
    # 每次查询用最新磁盘索引（避免全局单例缓存旧索引导致检索不到新沉淀内容）
    from core.knowledge import KnowledgeBase
    hits = KnowledgeBase().search(q, k=5)
    return jsonify([{"score": h["score"], "title": h["title"], "lang": h["lang"],
                     "source": h["source"],
                     "excerpt": h["text"][:200],
                     "text": h["text"] if full else None}
                    for h in hits])


@app.get("/api/problems")
def api_problems():
    return jsonify(list_problems())


@app.get("/api/problem")
def api_problem():
    """取单题详情（题意/函数签名/内置用例），供「动手写」编辑器预填。"""
    slug = (request.args.get("slug") or "").strip()
    if not slug:
        return jsonify(error="slug 必填"), 400
    try:
        p = get_problem(slug)
    except KeyError as e:
        return jsonify(error=str(e)), 404
    return jsonify(slug=p["slug"], title=p["title"], difficulty=p["difficulty"],
                   desc=p["desc"], signature=p.get("signature", ""),
                   tests=[{"args": a, "expected": e} for a, e in p["tests"]])


@app.post("/api/judge")
def api_judge():
    """用户提交自写代码，用题库内置测试判题：静态检查 + 逐测 + 泄漏抽检。"""
    body = request.get_json(force=True)
    slug = (body.get("slug") or "").strip()
    code = body.get("code") or ""
    if not slug:
        return jsonify(error="slug 必填"), 400
    try:
        p = get_problem(slug)
    except KeyError as e:
        return jsonify(error=str(e)), 404
    if not code.strip():
        return jsonify(error="代码为空"), 400
    try:
        detail = check_solution(p, code)
    except Exception as e:
        return jsonify(error=f"判题异常: {e}"), 500
    return jsonify(detail)


@app.get("/api/practices")
def api_practices_list():
    """列出 data/practice/ 下所有已保存的练习集（按时间倒序）。

    为什么需要：练习生成后只存在于内存 JOBS，服务一重启就查不到了，
    磁盘上的 JSON 却一直在——用户感觉"生成的练习无法查看"。
    这里提供磁盘目录接口，配 ?file= 取单个练习集完整内容。
    """
    practice_dir = data_dir() / "practice"
    file = (request.args.get("file") or "").strip()
    if file:
        # 安全：限制在 practice 目录内
        p = (practice_dir / file).resolve()
        try:
            inside = str(p).startswith(str(practice_dir.resolve()))
        except OSError:
            inside = False
        if not inside or not p.exists() or not p.is_file():
            return jsonify(error="练习文件不存在"), 404
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as e:
            return jsonify(error=f"练习文件损坏: {e}"), 500
        data["file"] = file
        return jsonify(data)
    flt = (request.args.get("lang") or "").strip()
    items = []
    if practice_dir.exists():
        for p in practice_dir.glob("*.json"):
            try:
                st = p.stat()
                raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            lang = str(raw.get("lang") or "")
            if flt and lang != flt:
                continue
            its = raw.get("items") or []
            topic = str(raw.get("topic") or "")
            # 附上该主题的作答进度，让用户一眼看到"这套做了几题"
            dft = _read_draft(lang, topic) or {}
            ditems = dft.get("items") or {}
            done = sum(1 for v in ditems.values() if v.get("passed"))
            items.append({
                "file": p.name,
                "lang": lang,
                "topic": topic,
                "done": done,
                "draft_updated": dft.get("updated_text") or "",
                "count": len(its),
                "titles": [str(i.get("title") or "") for i in its][:4],
                "weak_used": bool(raw.get("weak_used")),
                "mtime": time.strftime("%Y-%m-%d %H:%M",
                                       time.localtime(st.st_mtime)),
                "mtime_ts": st.st_mtime,
                "size": st.st_size,
            })
    items.sort(key=lambda x: -x["mtime_ts"])
    return jsonify(items=items, total=len(items),
                   langs=sorted({i["lang"] for i in items if i["lang"]}))


@app.get("/api/practices/by-topic")
def api_practices_by_topic():
    """按「语言+主题」汇总练习，供课程目录标注「这一课有几套练习」。

    主题匹配用宽松规则：练习 topic 可能写成「树与递归、动态规划入门」
    这种合并主题，所以用"包含"而不是全等。
    """
    lang = (request.args.get("lang") or "").strip()
    practice_dir = data_dir() / "practice"
    out = {}
    if practice_dir.exists():
        for p in practice_dir.glob("*.json"):
            try:
                st = p.stat()
                raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if lang and str(raw.get("lang") or "") != lang:
                continue
            topic = str(raw.get("topic") or "")
            for t in [x.strip() for x in topic.replace("、", ",").split(",") if x.strip()]:
                rec = out.setdefault(t, {"topic": t, "count": 0, "latest": "", "files": []})
                rec["count"] += 1
                m = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
                if m > rec["latest"]:
                    rec["latest"] = m
                rec["files"].append(p.name)
    return jsonify(lang=lang, topics=list(out.values()))


@app.post("/api/practice")
def api_practice():
    """强化学习闭环：出一组实操练习题（可选只练薄弱点），后台任务执行。"""
    body = request.get_json(force=True, silent=True) or {}
    lang = (body.get("lang") or "").strip()
    if lang not in LearningModule().languages():
        return jsonify(error="lang 无效"), 400
    topic = (body.get("topic") or "").strip()
    weak = bool(body.get("weak_only"))
    label = f"练习 {lang}:{topic or ('薄弱点' if weak else '下一课')}"
    return jsonify(job=_spawn("practice", label, lang=lang, topic=topic,
                              weak_only=weak,
                              cloud_first=body.get("cloud_first")))


@app.post("/api/practice/judge")
def api_practice_judge():
    """实时判题：沙箱运行学员代码，按关键输出行判定。"""
    body = request.get_json(force=True, silent=True) or {}
    code = body.get("code") or ""
    expects = body.get("expects") or []
    # lang 决定用哪个解释器执行：不传则按 Python（保持旧调用方兼容）
    lang = (body.get("lang") or "python").strip().lower()
    if not code.strip():
        return jsonify(error="代码为空"), 400
    try:
        r = LearningModule().judge_practice(code, expects, lang)
    except Exception as e:
        return jsonify(error=f"判题异常: {e}"), 500
    return jsonify(r)


@app.post("/api/practice/record")
def api_practice_record():
    """记录练习结果，维护薄弱点清单（progress.json）。"""
    body = request.get_json(force=True, silent=True) or {}
    lang = (body.get("lang") or "").strip()
    if not lang:
        return jsonify(error="lang 必填"), 400
    try:
        pr = LearningModule().record_practice(
            lang, (body.get("topic") or "").strip(),
            (body.get("title") or "").strip(), bool(body.get("passed")))
    except Exception as e:
        return jsonify(error=f"记录异常: {e}"), 500
    return jsonify(stats=pr)


# ===== 练习作答草稿：让「上次没做完的练习」下次能接着做 =====

def _draft_dir():
    d = data_dir() / "practice_draft"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _draft_key(lang: str, topic: str) -> str:
    """草稿按「语言 + 主题」定身份，而不是按生成时间。

    为什么不用文件名做 key：同一课可能反复生成多套练习（每次题目略变），
    但用户要接着做的是「这一课的练习」，不该因为重新生成就丢掉进度。
    主题可能含中文/标点，用 sha256 前 16 位做文件名，既安全又稳定。
    """
    import hashlib
    raw = f"{lang.strip()}||{topic.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _draft_path(lang: str, topic: str):
    d = _draft_dir().resolve()
    p = (d / (_draft_key(lang, topic) + ".json")).resolve()
    # 双保险：算出来的路径必须仍在草稿目录内
    if not str(p).startswith(str(d)):
        return None
    return p


def _read_draft(lang: str, topic: str):
    p = _draft_path(lang, topic)
    if not p or not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


@app.get("/api/practice/draft")
def api_practice_draft_get():
    """取某课练习的作答草稿。没有则返回空结构，前端不必区分 404。"""
    lang = (request.args.get("lang") or "").strip()
    topic = (request.args.get("topic") or "").strip()
    if not lang or not topic:
        return jsonify(error="lang 与 topic 必填"), 400
    d = _read_draft(lang, topic)
    if not d:
        return jsonify(lang=lang, topic=topic, items={}, updated=0, empty=True)
    return jsonify(d)


@app.post("/api/practice/draft")
def api_practice_draft_save():
    """保存作答进度。

    前端可在两种时机调用：
    - 停止输入约 1 秒后（防抖）自动保存草稿
    - 每次判题后保存通过状态
    只存「代码 / 是否通过 / 当前题号」，不存题目本身：
    题目会随重新生成而变化，代码才是用户真正的劳动成果。
    """
    body = request.get_json(force=True, silent=True) or {}
    lang = (body.get("lang") or "").strip()
    topic = (body.get("topic") or "").strip()
    if not lang or not topic:
        return jsonify(error="lang 与 topic 必填"), 400

    items_in = body.get("items")
    if not isinstance(items_in, dict):
        return jsonify(error="items 必须是对象"), 400

    # 规整：只保留 {code:str, passed:bool, tries:int}，避免任意结构塞进来
    items = {}
    for k, v in list(items_in.items())[:200]:
        idx = str(k)
        if not idx.isdigit():
            continue
        if not isinstance(v, dict):
            continue
        code = v.get("code")
        items[idx] = {
            "code": str(code)[:20000] if code is not None else "",
            "passed": bool(v.get("passed")),
            "tries": int(v.get("tries") or 0),
        }

    p = _draft_path(lang, topic)
    if not p:
        return jsonify(error="非法主题"), 400

    payload = {
        "lang": lang,
        "topic": topic,
        "items": items,
        "cursor": max(0, int(body.get("cursor") or 0)),
        "total": max(0, int(body.get("total") or 0)),
        "updated": time.time(),
        "updated_text": time.strftime("%Y-%m-%d %H:%M"),
    }
    try:
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                     encoding="utf-8")
    except OSError as e:
        return jsonify(error=f"保存失败: {e}"), 500
    passed = sum(1 for i in items.values() if i.get("passed"))
    return jsonify(ok=True, saved=len(items), passed=passed,
                   cursor=payload["cursor"], total=payload["total"],
                   updated_text=payload["updated_text"])


@app.delete("/api/practice/draft")
def api_practice_draft_clear():
    """清空某课作答草稿（重新开始）。"""
    lang = (request.args.get("lang") or "").strip()
    topic = (request.args.get("topic") or "").strip()
    if not lang or not topic:
        return jsonify(error="lang 与 topic 必填"), 400
    p = _draft_path(lang, topic)
    if p and p.exists():
        try:
            p.unlink()
        except OSError as e:
            return jsonify(error=f"删除失败: {e}"), 500
    return jsonify(ok=True)


@app.post("/api/review")
def api_review():
    """智能复习：按薄弱点/到期主题生成针对性复习卡。"""
    body = request.get_json(force=True, silent=True) or {}
    lang = (body.get("lang") or "").strip()
    if lang not in LearningModule().languages():
        return jsonify(error="lang 无效"), 400
    return jsonify(job=_spawn("smartreview", f"智能复习 {lang}",
                              lang=lang, cloud_first=body.get("cloud_first")))


@app.post("/api/run")
def api_run():
    """学习实操：运行用户编辑的代码（沙箱子进程 + 超时），返回 stdout。

    支持多语言：body.lang 指定（默认 python）。缺运行时时 error 里带
    明确的安装指引，而不是含糊的失败。
    """
    from core.codecheck import run_code
    body = request.get_json(force=True, silent=True) or {}
    code = body.get("code") or ""
    lang = (body.get("lang") or "python").strip().lower()
    if not code.strip():
        return jsonify(error="代码为空"), 400
    try:
        r = run_code(code, lang)
    except Exception as e:
        return jsonify(error=f"运行异常: {e}"), 500
    return jsonify(ok=r.get("ok"), output=r.get("output", ""),
                   error=r.get("error"), lang=lang)


@app.post("/api/explain")
def api_explain():
    """派发力扣题解讲解任务（思路/解法/复杂度/多解法对比/同类拓展），结果进任务区。"""
    body = request.get_json(force=True)
    slug = (body.get("slug") or "").strip()
    if not slug:
        return jsonify(error="slug 必填"), 400
    try:
        get_problem(slug)
    except KeyError as e:
        return jsonify(error=str(e)), 404
    return jsonify(job=_spawn("explain", slug, cloud_first=body.get("cloud_first")))


@app.get("/api/explains")
def api_explains_list():
    """列出所有已保存的本地讲解（侧边栏目录用）。

    返回每题的 slug/title/难度/字数/更新时间/是否有讲解，
    前端据此渲染「算法讲解目录」，点一下即可跳转查看，无需重新生成。
    """
    from modules.leetcode import list_problems, load_explain
    explain_dir = data_dir() / "explain"
    meta = {}
    if explain_dir.exists():
        for p in explain_dir.glob("*.md"):
            try:
                st = p.stat()
            except OSError:
                continue
            meta[p.stem] = {
                "chars": st.st_size,
                "mtime": time.strftime("%Y-%m-%d %H:%M",
                                       time.localtime(st.st_mtime)),
                "mtime_ts": st.st_mtime,
            }
    items = []
    for prob in list_problems():
        slug = prob["slug"]
        m = meta.pop(slug, None)
        items.append({"slug": slug, "title": prob["title"],
                      "difficulty": prob["difficulty"],
                      "has_explain": bool(m),
                      "chars": (m or {}).get("chars", 0),
                      "mtime": (m or {}).get("mtime", ""),
                      "mtime_ts": (m or {}).get("mtime_ts", 0)})
    # 讲解文件存在但题库已移除的（历史遗留），也列出来免得"看不见"
    for slug, m in sorted(meta.items(), key=lambda kv: -kv[1]["mtime_ts"]):
        items.append({"slug": slug, "title": slug, "difficulty": "?",
                      "has_explain": True, "chars": m["chars"],
                      "mtime": m["mtime"], "mtime_ts": m["mtime_ts"],
                      "orphan": True})
    return jsonify(items=items,
                   total=len(items),
                   with_explain=sum(1 for i in items if i["has_explain"]))


@app.get("/api/explain/<slug>")
def api_explain_get(slug):
    """读取本地已保存的讲解（无则 content 为空串）。"""
    from modules.leetcode import load_explain
    return jsonify(slug=slug, content=load_explain(slug))


@app.post("/api/explain/followup")
def api_explain_followup():
    """对已保存的讲解追问；回答自动追加进本地文档，后台任务执行。"""
    from modules.leetcode import explain_followup
    body = request.get_json(force=True)
    slug = (body.get("slug") or "").strip()
    q = (body.get("question") or "").strip()
    if not slug or not q:
        return jsonify(error="slug 与 question 必填"), 400
    try:
        get_problem(slug)
    except KeyError as e:
        return jsonify(error=str(e)), 404
    return jsonify(job=_spawn("followup", f"追问 {slug}", slug=slug, q=q,
                              cloud_first=body.get("cloud_first"),
                              _fn=explain_followup))


@app.get("/api/cloud")
def api_cloud():
    """返回云端模型池、当前 cloud_first 开关与通道状态。

    - models：按「可用性优先、兼顾性能」排序后的实际调用顺序（order 字段即优先级）
    - channels：冷却剩余、耗时估计与可用性画像（成功/失败/成功率/排序分）
    """
    r = router()
    models = []
    for tier in ("strong", "fast"):
        for i, m in enumerate(r._order_cloud(r._cloud_tier(strong=(tier == "strong"))), 1):
            prov = m.get("provider") or "config"
            models.append({"name": m.get("name"), "provider": prov,
                           "model": m.get("model"), "tier": m.get("tier"),
                           "order": i,
                           "source": "dsh-gateway" if prov == "dsh-gateway" else "config"})
    return jsonify(enabled=True, cloud_first=r.cloud_first_effective,
                   models=models, channels=r.channel_state())


@app.post("/api/cloud")
def api_cloud_set():
    """切换云端优先开关（运行时持久，不重启服务）。"""
    body = request.get_json(force=True, silent=True) or {}
    val = body.get("cloud_first")
    if val is not None:
        router().cloud["cloud_first"] = bool(val)
    return jsonify(cloud_first=router().cloud_first_effective)


@app.get("/api/history")
def api_history():
    """回顾已学内容：列出 data/languages 下的所有已学教程（按时间倒序），
    带 ?lang= 过滤；带 ?file= 返回该教程全文。"""
    langs_root = data_dir() / "languages"
    if not langs_root.exists():
        return jsonify(items=[])
    flt = (request.args.get("lang") or "").strip()
    file = (request.args.get("file") or "").strip()
    if file:
        # 安全：限制在 languages 目录内
        p = (langs_root / file).resolve()
        if not str(p).startswith(str(langs_root.resolve())):
            return jsonify(error="非法路径"), 400
        if not p.exists() or not p.is_file():
            return jsonify(error="文件不存在"), 404
        return jsonify(path=str(p), content=p.read_text(encoding="utf-8", errors="replace"))
    items = []
    for p in sorted(langs_root.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
        rel = str(p.relative_to(langs_root)).replace("\\", "/")
        lang = p.parts[-3] if len(p.parts) >= 3 else "?"
        stage = p.parts[-2] if len(p.parts) >= 2 else ""
        if flt and lang != flt:
            continue
        items.append({"file": rel, "lang": lang, "stage": stage,
                      "name": p.stem, "mtime": time.strftime("%Y-%m-%d %H:%M",
                                                             time.localtime(p.stat().st_mtime)),
                      "size": p.stat().st_size})
    return jsonify(items=items)


@app.post("/api/train")
def api_train():
    """一键训练（蒸馏→知识库→定制本地模型）。后台任务执行。"""
    body = request.get_json(force=True, silent=True) or {}
    topics = int(body.get("topics") or 5)
    skip_distill = bool(body.get("skip_distill"))
    desc = f"训练(topics={topics}, skip_distill={skip_distill})"
    return jsonify(job=_spawn("train", desc, topics=topics, skip_distill=skip_distill))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=7860, debug=False, threaded=True)
