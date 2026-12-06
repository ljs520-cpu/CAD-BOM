# -*- coding: utf-8 -*-
"""⑤ 通用区 · VLM chat 客户端（vlm_client）。

OpenAI 兼容 `/chat/completions` 的**原生 urllib 调用**（不依赖 SDK，兼容本地 vLLM）：
含「关思考」开关、超时、指数退避重试。这是全项目**唯一**的裸 HTTP 大模型调用实现。

去重来源（2026-10-15 · B2 通用区去重）
--------------------------------------
  · backend/cad_parser.py  `_vlm_chat` L1693（本模块正文即由该函数搬入）

调用方保留原函数名/签名做「薄包装」委托，**零行为变更**：
  · backend/cad_parser.py `_vlm_chat` → 委托本模块 `chat`；
  · backend/engine_bom.py `_get_vlm_chat()` 仍按原逻辑加载 CAD图层解析._vlm_chat（间接落到本模块）。
引擎内另有一套 `_call_vlm*`（2026-10-20 收敛：注入的 SDK client 优先、client=None 才回落
本模块，另带结果缓存）为**不同代码路径**，本次不动。
"""

import json
import os
import threading
import time

# ★ 2026-11-09（算法体检 D2）：取消/超时看门线程的轮询间隔（秒）。
#   太小=空转占 CPU；太大=取消响应迟钝。0.2s 足够让「点取消」几乎立刻生效。
_CANCEL_POLL_S = 0.2


def normalize_base_url(base):
    """把用户填的 OpenAI 兼容 Base URL 收敛成 SDK 需要的 `/v1` 形式。

    ★ 2026-11-27（魔搭模型测试 404）：用户把魔搭地址填成
      `https://api-inference.modelscope.cn/`，SDK 实际请求
      `/chat/completions`（缺 `/v1`）→ 404 page not found。
      同页另一条配置写的是 `.../v1` 才通。这里只对魔搭根地址补 `/v1`，
      已经带路径的（`/v1`、`/api/coding/v3`、内网网关）原样保留。
    """
    raw = (base or "").strip().rstrip("/")
    if not raw:
        return raw
    try:
        from urllib.parse import urlparse
        u = urlparse(raw)
        if (u.hostname or "").lower() == "api-inference.modelscope.cn" \
                and u.path in ("", "/"):
            return raw + "/v1"
    except Exception:                                    # noqa: BLE001
        pass
    return raw


def _abort_response(active):
    """尽力掐断一个在途请求：shutdown 底层 socket + close。

    ⚠ **跨平台事实（2026-11-09 实测，必须记住）**：
      · `HTTPResponse.close()` 打断不了阻塞的 recv（实测 20s 慢响应照样等满 20.1s）；
      · `sock.shutdown(SHUT_RDWR)` 在 **Linux** 上能立刻让阻塞 recv 返回；
        但在 **Windows/Winsock** 上**不能**打断另一个线程正在阻塞的 recv
        （实测同进程另一线程 shutdown(自身 socket) 后，recv 仍等满 9.71s、
        直到对端关闭才返回 b''）。
      · 更关键：`urllib.request.urlopen()` **返回时才交出响应对象**，而非流式端点
        「先推理完再回响应头」，阻塞就发生在 urlopen 内部 —— 此刻上层根本没有
        resp/socket 可掐（探过 `fp.raw._sock`，那时还不存在）。
      → 所以本函数是**尽力而为**：Linux 上真正打断（生产环境收益明确），Windows 上
        退化。**跨平台的硬保证由「deadline」承担**（见 chat 的 deadline 参数与
        _ai_chat_with_degrade）：socket 超时被切成不超过剩余预算，请求再长也长不过
        帧预算 → 不会出现 840s 僵尸。
    active —— {"resp": <响应或 None>, "abort": bool}
    """
    _r = active.get("resp")
    if _r is None:
        return
    try:
        _fp = getattr(_r, "fp", None)
        _sock = getattr(getattr(_fp, "raw", None), "_sock", None)
        if _sock is not None:
            try:
                import socket as _socket
                _sock.shutdown(_socket.SHUT_RDWR)   # Linux 上真正打断；Windows 上无效
            except Exception:                       # noqa: BLE001
                pass
            try:
                _sock.close()
            except Exception:                       # noqa: BLE001
                pass
    except Exception:                               # noqa: BLE001
        pass
    try:
        _r.close()
    except Exception:                               # noqa: BLE001
        pass


def _cancel_watch(cancel_event, active, done, deadline=None):
    """看门线程：cancel_event 一置位就尽力掐断在途请求（见 _abort_response 的平台说明）。

    ★ 2026-11-09（算法体检 D2）：
      旧实现只在「发起前 / 返回后 / 重试前」检查 cancel_event，一旦阻塞在等模型响应
      （实测可达数百秒）：
        · 用户点「取消」→ 上层 `_call_beat` 只是「不再等待」直接抛 InterruptedError，
          而这个 HTTP 请求仍在后台 daemon 线程里跑到底 → 服务端并发位被僵尸占着；
        · 逐帧 VLM N 个产品时，僵尸累积把端点打满，后续帧排队更慢（越取消越慢）。
      本线程做两件事：
        ① 置位 → 尽力掐断（Linux 见效，Windows 只能等 socket 超时 —— 故超时被
           deadline 切短，见 chat(deadline=...)）；
        ② 无 cancel_event 但设了 deadline 时，deadline 到了同样置 abort，让上层尽快
           放弃（不必等到 socket 超时才醒）。
    active   —— {"resp": ..., "abort": bool}
    done     —— threading.Event，正常路径结束时置位，让看门线程退出（避免泄漏）
    deadline —— time.time() 绝对时间戳 或 None；到点也置 abort（帧预算闸）
    """
    while not done.is_set():
        try:
            if cancel_event is not None and cancel_event.is_set():
                active["abort"] = True
                _abort_response(active)
                return
            if deadline is not None and time.time() >= deadline:
                active["abort"] = True
                _abort_response(active)
                return
        except Exception:                   # noqa: BLE001
            return
        done.wait(_CANCEL_POLL_S)


def _http_error_detail(e):
    """4xx 的**服务端原话**（响应体）拼进异常消息。

    ★ 2026-10-29（用户实报「逐帧 VLM 每张图都失败，但日志只有 HTTP Error 400」）：
      旧写法直接 `raise`，日志里全是同一句 `HTTP Error 400: Bad Request` —— 既分不清
      是「模型不支持图片」还是「图太大/参数不合法」，也无从下手改配置。vLLM / 网关的
      400 响应体里其实写着真正原因（如 `Model only support text input`、
      `image ... exceeds`、`max_tokens ... too large`），必须带出来。
    """
    body = ""
    try:
        body = e.read().decode("utf-8", "ignore").strip()
    except Exception:                                        # noqa: BLE001
        body = ""
    msg = "HTTP %d %s" % (e.code, getattr(e, "reason", "") or "")
    if body:
        msg += "｜服务端：%s" % body[:400]
    return msg


def thinking_flags(think, effort=None):
    """「思考模式开/关」的**三种写法一起发** —— 各家端点认的不一样，少发一种就可能静默失效。

    三种写法各认一家：
      · `chat_template_kwargs.enable_thinking` —— 本地 vLLM（Qwen3 系列，2026-10-08 实测只有这个生效）
      · 顶层 `enable_thinking` —— 阿里云端（qwen3-vl-plus 等）
      · 顶层 `thinking.type` —— 火山方舟 doubao-seed（2026-10-26 实测）与 DeepSeek 系

    ★ 2026-11-02 实测（deepseek-v4.1-flash @ 内网网关，同一张框架图）：
      只发前两种时**思考根本没关**（"关思考重试"仍烧 18552 字 reasoning、28.0s、正文靠运气）；
      补发顶层 `thinking=disabled` 后 reasoning 0 字、418 token、**2.9s**。
      当时 SDK 路径（PDF 解析主链路走的就是这条）只发前两种 →
      「思考耗尽 → 自动关思考重试」完全是空转，两次都空 → 抛错 → 整份图纸 0 部件。
      → **所有调大模型的地方（SDK 与裸 HTTP 两条路径）都必须用本函数，别再各自手写两种。**

    ★ 2026-11-27（思考预算）：DeepSeek-V4.1-Flash（火山方舟）支持
      `reasoning_effort: low/high/max`，用它把「思考强度」和「完成额度」分开：
      简单任务可 low，复杂 BOM 抽取保持 high；不要再靠关思考省 token。
      effort=None 时不发该字段，保持旧请求体逐字不变（老端点/老测试零回归）。

    不认的端点会忽略未知字段（实测三种并存无冲突）。
    """
    _t = bool(think)
    flags = {"enable_thinking": _t,
             "chat_template_kwargs": {"enable_thinking": _t},
             "thinking": {"type": "enabled" if _t else "disabled"}}
    _e = str(effort or "").strip().lower()
    if _e in ("low", "high", "max") and _t:
        flags["reasoning_effort"] = _e
    return flags


def _remaining_timeout(timeout, deadline):
    """本次 socket 超时 = min(timeout, deadline 剩余)。

    ★ 2026-11-09（D2 的跨平台硬保证）：Windows 上跨线程 shutdown 无法打断阻塞 recv
      （实测），所以「请求不超过帧预算」只能靠 **socket 超时本身**兜住 ——
      把每次请求的 timeout 切成「不超过剩余帧预算」，请求再长也长不过预算，
      不会再出现「deadline 已过、socket 还在 recv」的僵尸占用。
    deadline —— time.time() 绝对时间戳 或 None（不限）。
    """
    if deadline is None:
        return timeout
    try:
        _left = float(deadline) - time.time()
    except (TypeError, ValueError):
        return timeout
    if _left <= 0:
        return 0.01                       # 交给上层 _remaining_timeout<=0 的判定抛超时
    try:
        return min(float(timeout), _left)
    except (TypeError, ValueError):
        return timeout


def _get_cancel_event(cancel_event):
    """显式参数优先，其次取当前上下文的取消事件（ContextVar 携带，见 cancel_ctx）。"""
    if cancel_event is not None:
        return cancel_event
    try:
        from common.cancel_ctx import current_cancel_event
        return current_cancel_event()
    except Exception:                                        # noqa: BLE001
        return None


def chat(cfg, messages, timeout=600, max_tokens=32768, retries=3, retry_delay=2.0,
         temperature=None, cancel_event=None, deadline=None, reasoning_effort=None):
    # temperature：显式温度，None 时取 cfg['temperature']，缺省 0.0。
    # ★ 2026-10-14：默认从 0.1 改成 0.0 —— 用户反馈「同一张图跑两遍价格工序就变了」，
    #   温度 0.1 是漂移源之一；BOM 提取要的是稳定复现，不是文采。

    """调用 OpenAI 兼容 /chat/completions（百炼 / DeepSeek / 本地 vLLM 均适用）。

    ⚠ 关 thinking（2026-10-08 实测）：本地 qwen38-27b-fp8 默认开思考，
    给一段几何 JSON 时 2048 token 全被 reasoning 吃掉 → finish_reason=length、
    content=null，表现为「模型没返回」。必须靠顶层 `chat_template_kwargs`
    关掉（实测五种写法里只有这一种生效；`enable_thinking` 放顶层或 extra_body 都无效）。
    关掉后同任务 token 357→163、耗时 5.6s→2.6s。

    ⚠ 重试（2026-10-12 修「解析不稳定」的真根）：无属性块图纸（英文外单图）
    的 BOM **完全靠这一次 HTTP 调用**。旧版单发无重试，本地 vLLM 偶发超时/连接重置/
    5xx → 上层 parts 直接 0 行，同一文件连跑三次 36→0→0（实测）。
    现在：网络类错误与 429/5xx 指数退避重试；4xx（除 429）是请求本身的问题，
    重试也是同样结果，直接抛出。"""
    import time
    import urllib.error
    import urllib.request
    url = normalize_base_url(cfg.get("base_url")) + "/chat/completions"
    if not url.startswith("http"):
        raise RuntimeError("未配置 VLM base_url")
    key = cfg.get("api_key") or os.environ.get(cfg.get("api_key_env") or "DATA_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        _t = float(temperature if temperature is not None else cfg.get("temperature", 0.0))
    except (TypeError, ValueError):
        _t = 0.0
    body = {"model": cfg.get("model"), "messages": messages,
            "temperature": _t,
            "max_tokens": cfg.get("max_tokens", max_tokens)}
    # ★ 2026-11-23（VLM 减负 P2-8）：结构化输出开关。对支持 response_format 的端点
    #   （百炼 qwen-vl / OpenAI 兼容新端点）开启后模型保证吐合法 JSON，可省掉大量"截断抢救"；
    #   默认关闭（老端点/vLLM 不认该字段），行为与改动前逐字一致。
    #   注意：即使开启，biz_vlm_parse 的 _extract_json 抗截断兜底仍保留 —— 端点可能静默忽略。
    if cfg.get("json_mode"):
        body["response_format"] = {"type": "json_object"}
    # 2026-10-14 修：原写法 `is not False` 语义是反的 —— 配 False 反而**开**思考、
    #   配 True 却被关掉，等于「想开思考只能配 False」，前端根本无从下手。
    #   现统一：enable_thinking=True 开思考，False/缺省 关思考（默认关）。
    #   开思考必须抬高 max_tokens 下限：实测 max_tokens=800 会被思考过程全部吃光，
    #   content 返回空 → 上层拿到空 → 解析 0 部件。
    # 三种写法（vLLM / 阿里云端 / DeepSeek·方舟各认一种）统一由 thinking_flags 出，
    #   别再在这里手写其中两种 —— 2026-11-02 那次「0 部件」就是别处只发两种造成的。
    _think = bool(cfg.get("enable_thinking"))
    _eff = (reasoning_effort if reasoning_effort is not None
            else cfg.get("reasoning_effort"))
    body.update(thinking_flags(_think, _eff if _think else None))
    if _think:
        body["max_tokens"] = max(int(body.get("max_tokens") or 0), 8192)
    data = json.dumps(body).encode("utf-8")
    # ★ 2026-10-17：重试原样静默是「卡死观感」的另一半根源 —— 超时一次白等一轮
    #   timeout，3 次累加可达 30 分钟，界面只有一条「正在识别」。这里把每次失败、
    #   载荷体积、等待时长打出来（统一重试可见化，BOM 抽取走本函数后亦复用此日志口径）。
    _payload_mb = len(data) / 1048576.0
    last_err = None
    # ★ 2026-11-09（算法体检 D2）：**在途请求尽量可中断 + 预算硬闸**。
    #   旧口径只在「发起前 / 返回后 / 重试前」检查 cancel_event —— 一旦阻塞在等模型
    #   响应（非流式端点「先算完再回响应头」，实测可达数百秒），取消/帧超时完全不生效：
    #   上层 `_call_beat` 只是「不再等待」直接抛 TimeoutError，而 HTTP 请求仍在
    #   后台线程里跑到底 = 僵尸请求（占着服务端并发位、逐帧 N 个产品时把端点打满）。
    #   两条措施（各自能力边界已实测，见 _abort_response / _remaining_timeout）：
    #     ① 看门线程：cancel_event 置位即尽力掐断（Linux 真生效；Windows 跨线程
    #        shutdown 不能打断阻塞 recv，实测退化）；
    #     ② **deadline 切分 socket 超时**：每次请求 timeout ≤ 剩余帧预算 → 请求再长
    #        也长不过预算。这条是**跨平台硬保证**，也是「不再有 840s 僵尸」的真正兜底。
    _cancel_event = _get_cancel_event(cancel_event)
    _active = {"resp": None, "abort": False}
    _done = threading.Event()

    def _cancelled():
        """取消是否已生效 —— 显式参数与 contextvar 两条来源已由 _get_cancel_event 归一。"""
        return _cancel_event is not None and _cancel_event.is_set()

    if _cancel_event is not None or deadline is not None:
        threading.Thread(target=_cancel_watch,
                         args=(_cancel_event, _active, _done, deadline),
                         daemon=True).start()
    try:
        for attempt in range(max(1, int(retries))):
            # 2026-10-21：用户取消后不再发起新请求 / 不再重试等待（单次超时可能 600s，
            # 旧实现取消后仍会把 3 次重试跑完）。
            if _cancelled():
                raise InterruptedError("用户取消了解析")
            _active["resp"] = None
            _to = _remaining_timeout(timeout, deadline)
            if deadline is not None and _to is not None and _to <= 0.011:
                raise TimeoutError("VLM 调用超出本次总预算（deadline 已到，未再发起请求）")
            req = urllib.request.Request(url, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=_to) as r:
                    _active["resp"] = r
                    if _active["abort"] or _cancelled():
                        raise InterruptedError("用户取消了解析")
                    _payload = json.loads(r.read().decode("utf-8"))
                if _cancelled():
                    raise InterruptedError("用户取消了解析")
                return _payload
            except urllib.error.HTTPError as e:
                # 4xx（除 429 限流）= 请求本身有问题，重试无意义
                if 400 <= e.code < 500 and e.code != 429:
                    # 2026-10-29：带出服务端原话（旧写法只留 "HTTP Error 400: Bad Request"）
                    raise RuntimeError(_http_error_detail(e)) from e
                last_err = e
            except InterruptedError:
                raise
            except Exception as e:                            # noqa: BLE001
                # 被看门线程掐断 / 因 deadline 到点而被 abort → 统一翻译成「取消」
                if _active["abort"] or _cancelled():
                    raise InterruptedError("用户取消了解析") from e
                last_err = e
            if attempt < max(1, int(retries)) - 1:
                if _cancelled():
                    raise InterruptedError("用户取消了解析")
                # 剩余预算不够再等一轮退避 → 直接抛，别把总预算耗在空等上
                _left = None if deadline is None else deadline - time.time()
                _wait = retry_delay * (attempt + 1)
                if _left is not None and _left <= _wait:
                    raise TimeoutError(
                        "VLM 调用超出本次总预算（剩余 %.0fs < 退避 %.0fs，停止重试）"
                        % (max(0.0, _left), _wait))
                print("[VLM] 第 %d 次调用失败：%s: %s → %.0fs 后原样重试"
                      "（载荷 %.1fMB · 单次超时 %ss · 共 %d 次；"
                      "若持续超时请减小喂图张数/降分辨率或换更快的端点）"
                      % (attempt + 1, type(last_err).__name__, str(last_err)[:120],
                         _wait, _payload_mb, timeout, retries))
                time.sleep(_wait)
    finally:
        _done.set()                      # 让看门线程退出（避免每次调用泄漏一个线程）
    raise last_err if last_err else RuntimeError("VLM 调用失败")


# ==========================================================================
# 视觉能力探测（2026-11-16）
# ==========================================================================
# 为什么必须有这一层（亚振无锡项目图纸实测，一次真实的「假成功」）：
#   当时默认模型是 deepseek-ai/DeepSeek-V4.1-Flash-1017（魔搭），`use_ai` 只看
#   base_url+model 是否存在 → 判为「配了 VLM」→ 每张图框照样 base64 喂过去，
#   日志一路「✅ VLM 返回（13.0s）、结构归一 26 行」，看上去全链路正常。
#   实测发一张写着 TJCEA8IT 的图，同一端点回**空字符串** —— 图片被彻底忽略。
#   结果就是：图注、标题栏、明细栏一个字都没读到，模型只在文本里猜，
#   用户看到的却是「AI 读图完成」。
#
# 判定不能靠模型名：同一网关下
#   · qwen3.8-flash-next-iq3_s            名字没有 "vl"，却能准确读出图上随机码；
#   · deepseek-ai/DeepSeek-V4.1-Flash     名字里有 Flash，却完全看不见图。
# 所以唯一可靠的办法是**发一张带随机码的图，看它能不能复述**。
#
# 成本：一次 1.5s 级别的请求，按 (base_url, model) 进程内缓存，一轮解析只探一次。
# 覆盖：环境变量 CAD_VLM_VISION=1/0 可强制「有/无」，跳过探测
#       （离线环境不想发请求、或已知端点行为特殊时用）。
_VISION_PROBE_CACHE = {}


def _probe_png_dataurl(digits):
    """造一张只有 6 位数字的白底 PNG（data URL 形式）。PIL 不可用时返回 None。"""
    try:
        import base64
        import io

        from PIL import Image, ImageDraw, ImageFont
    except Exception:                                  # noqa: BLE001
        return None
    try:
        img = Image.new("RGB", (430, 150), "white")
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("arial.ttf", 68)
        except Exception:                              # noqa: BLE001
            font = ImageFont.load_default()
        draw.text((28, 32), str(digits), fill="black", font=font)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:                                  # noqa: BLE001
        return None


def model_supports_vision(cfg, timeout=10, cancel_event=None, log=None, use_cache=True):
    """当前配置的模型到底能不能读图 → True / False / None(探测不了)。

    返回 None 的三种情况都要当「未知」处理（保守起见仍按原流程喂图，但别声称
    「AI 看图完成」）：PIL 不可用无法造探针图、端点报错、返回结构不认识。

    ★ 2026-11-19（性能）：探针**只用于打一句告警**，成功/失败都必须缓存，且不再重试。
     实测慢端点（内网 qwen 读图实测 71~343s）上探针 30s 超时 × 2 次 = 每次解析白等
      60s（占一次 595s 解析的 10%，日志：「[VLM·探针] 视觉探测失败（TimeoutError）」，
      之后流程照旧喂图 —— 探测结果对业务零影响）。现在：单次 10s、不重试、失败也写缓存
      （同进程内只付一次）。必须跳过时设 CAD_VLM_VISION=1。
    """
    _env = str(os.environ.get("CAD_VLM_VISION", "") or "").strip().lower()
    if _env in ("1", "true", "yes", "on"):
        return True
    if _env in ("0", "false", "no", "off"):
        return False
    _base = str(cfg.get("base_url") or "").rstrip("/")
    _model = str(cfg.get("model") or "")
    if not (_base and _model):
        return False
    _ck = _base + "|" + _model + "|" + str(bool(cfg.get("enable_thinking")))
    if use_cache and _ck in _VISION_PROBE_CACHE:
        return _VISION_PROBE_CACHE[_ck]
    import random
    _code = "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
    _url = _probe_png_dataurl(_code)
    if not _url:
        if use_cache:
            _VISION_PROBE_CACHE[_ck] = None          # 造不出探针图：同进程不再重试
        if log:
            log.append("[VLM·探针] 无法构造探针图（PIL 不可用）→ 视觉能力未知，按原流程继续")
        return None
    _msgs = [{"role": "user", "content": [
        {"type": "text", "text": "只回答图片里那串大写字母和数字，不要解释、不要加标点。"},
        {"type": "image_url", "image_url": {"url": _url}},
    ]}]
    try:
        _payload = chat(cfg, _msgs, timeout=timeout, max_tokens=32, retries=0,
                        cancel_event=cancel_event)
        _txt = str(((_payload or {}).get("choices") or [{}])[0]
                   .get("message", {}).get("content") or "")
    except InterruptedError:
        raise
    except Exception as _e:                            # noqa: BLE001
        if use_cache:
            _VISION_PROBE_CACHE[_ck] = None          # ★ 失败也缓存：慢端点每次解析都探 = 白等
        if log:
            log.append("[VLM·探针] 视觉探测失败（%s: %s）→ 视觉能力未知，按原流程继续"
                       "（本次已跳过重复探测）"
                       % (type(_e).__name__, str(_e)[:80]))
        return None
    _ok = _code in _txt.upper()
    if use_cache:
        _VISION_PROBE_CACHE[_ck] = _ok
    if log:
        log.append("[VLM·探针] %s @ %s → %s（探针码 %s / 回复 %r）"
                   % (_model, _base, "能读图" if _ok else "读不出图（图片被忽略）",
                      _code, _txt[:24]))
    return _ok
