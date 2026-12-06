"""
读取 prompt.md -> 调用 OpenAI 兼容接口 -> 流式打印回答 -> 打印 API 返回的完整 JSON。

用法（Windows PowerShell 用 --model，bash 用环境变量都行）：
    python call_model_stream.py                       # 用默认模型（models.json 第一个）
    python call_model_stream.py --model "[K1]gemini-4-carbon"
    MODEL_ID=gemini-3-flash python call_model_stream.py   # bash 写法
    python call_model_stream.py --list                # 列出可用模型 id
    python call_model_stream.py D:/tmp/other.md       # 指定其他 prompt 文件

也可以直接用环境变量覆盖：
    BASE_URL=http://127.0.0.1:8788/v1 API_KEY=xxx MODEL=gemini-3-flash python call_model_stream.py
运行后会在脚本同目录生成 output_模型名_时间戳.md，内容 = 终端完整输出（流式正文 + JSON）。
只依赖 Python 标准库，无需 pip install。
"""

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from io import StringIO
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
MODELS_JSON = Path.home() / ".workbuddy" / "models.json"


class Tee:
    """同时写到终端和内存，保证流式输出实时可见又完整落盘。"""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for stream in self.streams:
            stream.write(text)

    def flush(self):
        for stream in self.streams:
            stream.flush()


def load_target():
    """优先从 WorkBuddy models.json 取模型和密钥，否则用环境变量。"""
    models = []
    if MODELS_JSON.exists():
        try:
            data = json.loads(MODELS_JSON.read_text(encoding="utf-8"))
            models = data if isinstance(data, list) else []
        except Exception:
            pass

    wanted = os.getenv("MODEL_ID")
    if wanted:
        hit = next((m for m in models if m.get("id") == wanted), None)
        if not hit:
            raise SystemExit(f"models.json 中找不到模型 id: {wanted}（可用 --list 查看）")
    else:
        hit = models[0] if models else None

    if hit:
        endpoint = str(hit.get("url") or "").rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint += "/chat/completions"
        return endpoint, hit.get("apiKey") or "", hit.get("model") or hit["id"]

    endpoint = os.getenv("BASE_URL", "").rstrip("/")
    if endpoint and not endpoint.endswith("/chat/completions"):
        endpoint += "/chat/completions"
    api_key = os.getenv("API_KEY", "")
    model = os.getenv("MODEL", "")
    if not (endpoint and model):
        raise SystemExit("没有可用模型配置：请设置 MODEL_ID，或 BASE_URL + API_KEY + MODEL")
    return endpoint, api_key, model


def stream_chunks(endpoint, api_key, model, prompt):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "stream_options": {"include_usage": True},  # 拿出来用量的关键参数
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    # 本机代理地址不走系统代理，否则容易挂住不返回
    hostname = urlparse(endpoint).hostname
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if hostname in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )

    for attempt in range(2):
        req = urllib.request.Request(
            endpoint, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            chunks = []
            with opener.open(req, timeout=600) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    chunks.append(obj)  # 保留原始分片，最后完整打印
                    for choice in obj.get("choices") or []:
                        delta = choice.get("delta") or {}
                        text = delta.get("content")
                        if text:
                            print(text, end="", flush=True)
            return chunks
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", "replace")
            # 少数兼容层不认 stream_options，去掉后重试一次
            if attempt == 0 and "stream_options" in err:
                body.pop("stream_options", None)
                continue
            raise SystemExit(f"HTTP {e.code}: {err[:500]}") from e
    return []


def main():
    if "--list" in sys.argv:
        models = json.loads(MODELS_JSON.read_text(encoding="utf-8")) if MODELS_JSON.exists() else []
        for m in models:
            print(m.get("id", ""))
        return

    args = sys.argv[1:]
    if "--model" in args:
        i = args.index("--model")
        if i + 1 >= len(args):
            raise SystemExit("--model 后面要跟模型 id")
        os.environ["MODEL_ID"] = args[i + 1]
        del args[i:i + 2]

    prompt_path = Path(args[0]) if args else HERE / "prompt.md"
    if not prompt_path.exists():
        raise SystemExit(f"找不到 prompt 文件：{prompt_path}")
    prompt = prompt_path.read_text(encoding="utf-8")

    endpoint, api_key, model = load_target()

    buffer = StringIO()
    original_stdout = sys.stdout
    sys.stdout = Tee(original_stdout, buffer)
    try:
        print(f"[调用模型] {model}\n[接口地址] {endpoint}\n[Prompt 文件] {prompt_path}\n")
        print("===== 流式输出 =====")
        chunks = stream_chunks(endpoint, api_key, model, prompt)

        print("\n\n===== API 返回的完整 JSON（全部 SSE 分片）=====")
        print("```json")
        print(json.dumps(chunks, ensure_ascii=False, indent=2))
        print("```")
    finally:
        sys.stdout = original_stdout

    # Windows 文件名不能含 \ / : * ? " < > |，统一替换成下划线
    safe_model = re.sub(r'[\\/:*?"<>|]', "_", model).strip(" .") or "model"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = HERE / f"output_{safe_model}_{timestamp}.md"
    output_path.write_text(buffer.getvalue(), encoding="utf-8")
    print(f"\n[已保存完整输出] {output_path}")


if __name__ == "__main__":
    main()
