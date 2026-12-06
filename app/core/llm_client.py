import json
import os
import re
import asyncio
import httpx
import logging
import hashlib
from typing import AsyncGenerator, List, Dict, Any, Union, Optional
from datetime import datetime

# Load config
# The config file is located one level above the project root directory
CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "LLM_config.json")

# WorkBuddy 的模型清单（第二路模型来源）
MODELS_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "models.json")

# 思考强度可选项。上游（Gemini OpenAI 兼容层）只接受 low/medium/high，
# 传 none/minimal 会被判 400，因此“关闭思考”实际映射为 low。
THINKING_LEVELS = ("low", "medium", "high")


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logging.error(f"Failed to load config from {CONFIG_PATH}: {e}")
        return {}


def load_models_config():
    try:
        with open(MODELS_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as e:
        logging.error(f"Failed to load models config from {MODELS_CONFIG_PATH}: {e}")
        return []


def _norm_endpoint(url: str) -> str:
    """把 base_url 或完整 endpoint 归一化为完整的 chat/completions 地址。"""
    if not url:
        return ""
    u = url.rstrip("/")
    if u.endswith("/chat/completions"):
        return u
    return f"{u}/chat/completions"


config = load_config()


class LLMClient:
    def __init__(self):
        # ---- 模型注册表：id -> 描述 ----
        self.models: Dict[str, Dict[str, Any]] = {}
        self._build_registry()

        # 当前默认模型（可在请求级覆盖，不做全局可变状态）
        self.default_model_id = next(iter(self.models), None)

        self.debug_mode = config.get("debug_mode", False)
        self.mock_chunk_count = config.get("mock_chunk_count", 10)

        self.log_dir = os.path.join(os.path.dirname(__file__), "log")
        os.makedirs(self.log_dir, exist_ok=True)

        # Mock 响应存储路径
        self.mock_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "mock_responses"
        )
        os.makedirs(self.mock_dir, exist_ok=True)

        if not self.models:
            logging.warning("Warning: 没有可用的模型配置（LLM_config.json / models.json 均未读到）")

        if self.debug_mode:
            logging.info("LLM 调试模式已开启：将优先使用 data/mock_responses 中的打桩数据")

        # 不再全局复用连接池：上游代理偶发“连接已建立但永不返回数据”，
        # 复用会让后续请求排在一条僵死连接后无限等待。改为每次请求独立连接。
        self.timeout = httpx.Timeout(600.0, connect=30.0, pool=60.0)

        # 最近一次非流式调用的用量（流式用量随分片送出）
        self.last_usage: Optional[Dict[str, Any]] = None

    def _new_client(self, endpoint: str = "") -> httpx.AsyncClient:
        """
        为单次请求创建独立的 HTTP 客户端（显式禁用 HTTP/2）。

        本机地址（127.0.0.1 / localhost）不走系统代理：在有 HTTP_PROXY 的环境下，
        async 客户端连接本机端口会一直挂住不返回（同步客户端却正常），关掉后立即通。
        """
        is_local = bool(re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:|/|$)", endpoint or ""))
        return httpx.AsyncClient(
            timeout=self.timeout,
            http1=True,
            http2=False,
            trust_env=not is_local,
        )

    # ------------------------------------------------------------------
    # 模型注册表
    # ------------------------------------------------------------------
    def _build_registry(self):
        """合并两路模型来源：本地 LLM_config.json 与 WorkBuddy models.json。"""
        # 1) 本地配置：兼容旧版单模型写法，同时支持 models 数组
        base_url = config.get("deepseek_base_url")
        api_key = config.get("deepseek_api_key")
        model_name = config.get("model_name", "deepseek-chat")

        if base_url and api_key:
            self._register(
                model_id=model_name,
                display_name=f"{model_name}（本地配置）",
                endpoint=_norm_endpoint(base_url),
                api_key=api_key,
                model_field=model_name,
                supports_reasoning=False,
                can_disable_thinking=False,
                source="LLM_config.json",
            )

        for item in config.get("models") or []:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or item.get("model") or "").strip()
            if not mid:
                continue
            self._register(
                model_id=mid,
                display_name=item.get("name") or mid,
                endpoint=_norm_endpoint(item.get("url") or item.get("base_url") or base_url or ""),
                api_key=item.get("api_key") or item.get("apiKey") or api_key or "",
                model_field=item.get("model") or mid,
                supports_reasoning=bool(item.get("supports_reasoning", item.get("supportsReasoning", False))),
                can_disable_thinking=bool((item.get("reasoning") or {}).get("canDisableThinking", False)),
                source="LLM_config.json",
            )

        # 2) WorkBuddy models.json：id 即上游 model 字段
        for m in load_models_config():
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            self._register(
                model_id=mid,
                display_name=m.get("name") or mid,
                endpoint=_norm_endpoint(m.get("url", "")),
                api_key=m.get("apiKey", ""),
                model_field=mid,
                supports_reasoning=bool(m.get("supportsReasoning", False)),
                can_disable_thinking=bool((m.get("reasoning") or {}).get("canDisableThinking", False)),
                source="models.json",
            )

    def _register(self, model_id, display_name, endpoint, api_key,
                  model_field, supports_reasoning, can_disable_thinking, source):
        if not endpoint:
            return
        if model_id in self.models:
            # 同名时以 models.json 为主，避免旧配置覆盖新配置
            if self.models[model_id].get("source") == "models.json":
                return
        self.models[model_id] = {
            "id": model_id,
            "name": display_name,
            "endpoint": endpoint,
            "api_key": api_key,
            "model_field": model_field,
            "supports_reasoning": supports_reasoning,
            "can_disable_thinking": can_disable_thinking,
            "source": source,
        }

    def reload_models(self):
        """重新读取模型清单（新增模型后无需重启服务）。"""
        self.models.clear()
        self._build_registry()
        if self.default_model_id not in self.models:
            self.default_model_id = next(iter(self.models), None)
        return self.list_models()

    def list_models(self) -> List[Dict[str, Any]]:
        """对外暴露的模型列表（不含密钥等敏感字段）。"""
        out = []
        for m in self.models.values():
            out.append({
                "id": m["id"],
                "name": m["name"],
                "source": m["source"],
                "supports_reasoning": m["supports_reasoning"],
                "can_disable_thinking": m["can_disable_thinking"],
            })
        # 按来源分组排序，界面更好找
        out.sort(key=lambda x: (x["source"], x["name"]))
        return out

    def resolve_model(self, model_id: Optional[str]) -> Dict[str, Any]:
        """根据 id 取模型描述，未指定或找不到时回退到默认模型。"""
        if model_id and model_id in self.models:
            return self.models[model_id]
        if self.default_model_id and self.default_model_id in self.models:
            return self.models[self.default_model_id]
        if self.models:
            return next(iter(self.models.values()))
        raise ValueError("没有可用的模型配置")

    # 兼容旧调用方式：设置默认模型（不再修改全局凭证，仅改默认 id）
    def set_model(self, model_id: str, thinking_mode: bool = False):
        if model_id not in self.models:
            raise ValueError(f"Model {model_id} not found")
        self.default_model_id = model_id
        self.thinking_mode = thinking_mode

    @staticmethod
    def _rough_tokens(text: str) -> int:
        """
        粗略 token 估算（上游没返回 usage 时兜底）。
        中日韩字符按 1 token，其余字符约 4 字符 1 token。
        """
        if not text:
            return 0
        cjk = len(re.findall(r"[\u3000-\u9fff\uf900-\ufaff\u3040-\u30ff]", text))
        rest = len(text) - cjk
        return cjk + (rest + 3) // 4

    def _estimate_usage(self, messages, output_text: str, reasoning_text: str = "") -> Dict[str, Any]:
        """按字符数粗略估算 token 用量，估算结果带 estimated 标记。"""
        prompt_text = json.dumps(
            [{"role": m.get("role"), "content": m.get("content")} for m in messages],
            ensure_ascii=False,
        )
        prompt_tokens = self._rough_tokens(prompt_text)
        reasoning_tokens = self._rough_tokens(reasoning_text)
        completion_tokens = self._rough_tokens(output_text) + reasoning_tokens
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "reasoning_tokens": reasoning_tokens or None,
            "estimated": True,
        }

    def _generate_hash(self, messages: List[Dict[str, str]]) -> str:
        """
        根据 messages 内容生成 SHA256 Hash 值。
        用于标识唯一的请求并作为 Mock 文件名。
        """
        message_str = json.dumps(messages, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(message_str.encode('utf-8')).hexdigest()[:16]

    def _parse_mock_markdown(self, file_path: str) -> Dict[str, Any]:
        """解析 Markdown 格式的 Mock 数据。"""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            response_pattern = r"## Response\n(.*?)(?:\n## |\Z)"
            response_match = re.search(response_pattern, content, re.DOTALL)
            response_content = response_match.group(1).strip() if response_match else content.strip()

            stream_chunks = self._split_into_chunks(response_content)

            return {
                "response_content": response_content,
                "stream_chunks": stream_chunks
            }
        except Exception as e:
            logging.error(f"解析 Markdown Mock 文件失败: {e}")
            return {"response_content": "", "stream_chunks": []}

    def _split_into_chunks(self, text: str) -> List[str]:
        """根据 self.mock_chunk_count 将文本平分为 N 份，用于模拟流式输出。"""
        if not text:
            return []

        num_chunks = self.mock_chunk_count
        length = len(text)
        size = max(1, length // num_chunks)
        chunks = []
        for i in range(num_chunks):
            start = i * size
            if i == num_chunks - 1:
                chunk = text[start:]
            else:
                chunk = text[start:start + size]
            if chunk:
                chunks.append(chunk)
        return chunks

    def _log_to_markdown(self, messages, response_content, model_id: str = ""):
        """将对话记录到本地 markdown 文件，方便调试。"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        log_file_path = os.path.join(self.log_dir, f"log_{timestamp}.md")

        try:
            with open(log_file_path, "w", encoding="utf-8") as f:
                f.write("# LLM Conversation Log\n\n")
                if model_id:
                    f.write(f"**Model:** {model_id}\n\n")

                f.write("## Request\n\n")
                for message in messages:
                    f.write(f"**Role:** {message['role']}\n\n")
                    f.write("\n")
                    f.write(f"{message['content']}\n")
                    f.write("\n\n")

                f.write("---\n\n")
                f.write("## Response\n\n")
                f.write("\n")
                f.write(f"{response_content}\n")
                f.write("\n")
        except Exception as e:
            logging.error(f"记录 LLM 对话失败: {e}")

    async def chat_completion(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        stream: bool = False,
        model_id: Optional[str] = None,
        thinking: Optional[bool] = None,
    ) -> Union[str, AsyncGenerator[Any, None]]:
        """
        异步调用大模型进行聊天补全。

        :param messages: 对话历史消息列表
        :param temperature: 采样温度
        :param stream: 是否流式
        :param model_id: 指定使用的模型 id，None 则用默认模型
        :param thinking: 是否开启深度思考，None 表示不干预（用上游默认）
        :return: 非流式返回字符串；流式返回异步生成器，
                 产出 dict: {"type": "content"|"reasoning", "text": str}
        """
        model = self.resolve_model(model_id)
        request_hash = self._generate_hash(messages)

        logging.info(f"===================== LLM Request (Hash: {request_hash}, Model: {model['id']}) =====================")
        logging.info(json.dumps(messages, indent=2, ensure_ascii=False))
        logging.info("=====================================================")

        # 调试模式：优先返回 Mock 数据
        if self.debug_mode:
            mock_file_path = None
            if isinstance(self.debug_mode, str):
                mock_file_path = os.path.join(self.mock_dir, self.debug_mode)
            elif self.debug_mode is True:
                md_file = os.path.join(self.mock_dir, f"{request_hash}.md")
                json_file = os.path.join(self.mock_dir, f"{request_hash}.json")
                if os.path.exists(md_file):
                    mock_file_path = md_file
                elif os.path.exists(json_file):
                    mock_file_path = json_file

            if mock_file_path and os.path.exists(mock_file_path):
                try:
                    if mock_file_path.endswith(".json"):
                        with open(mock_file_path, "r", encoding="utf-8") as f:
                            mock_data = json.load(f)
                    else:
                        mock_data = self._parse_mock_markdown(mock_file_path)

                    logging.info(f"使用 Mock 数据返回: {mock_file_path}")

                    if stream:
                        async def mock_stream_generator():
                            for chunk in mock_data.get("stream_chunks", []):
                                yield {"type": "content", "text": chunk}
                        return mock_stream_generator()
                    return mock_data.get("response_content", "")
                except Exception as e:
                    logging.error(f"读取 Mock 文件失败: {e}，将回退到真实 API 调用。")

        headers = {
            "Authorization": f"Bearer {model['api_key']}",
            "Content-Type": "application/json",
        }
        data: Dict[str, Any] = {
            "model": model["model_field"],
            "messages": messages,
            "temperature": temperature,
            "stream": stream,
        }

        # 思考强度：上游只接受 low/medium/high；关闭思考映射为 low
        if model["supports_reasoning"] and thinking is not None:
            data["reasoning_effort"] = "high" if thinking else "low"

        try:
            if stream:
                async def async_stream_generator():
                    full_response_for_log = ""
                    reasoning_for_usage = ""
                    usage_info = None
                    produced = False

                    # 主动索要用量：OpenAI 兼容流默认不返回 usage，需 stream_options 显式打开
                    body = dict(data)
                    body["stream_options"] = {"include_usage": True}

                    try:
                        for attempt in (0, 1):
                            try:
                                async with self._new_client(model["endpoint"]) as client:
                                    async with client.stream("POST", model["endpoint"], headers=headers, json=body) as response:
                                        if response.status_code >= 400:
                                            err_text = (await response.aread()).decode("utf-8", "ignore")
                                            # 个别兼容层不认 stream_options，去掉后重试一次
                                            if attempt == 0 and not produced and "stream_options" in err_text:
                                                logging.warning(f"上游不接受 stream_options，降级重试: {err_text[:120]}")
                                                body.pop("stream_options", None)
                                                continue
                                            # 429/5xx 属于上游临时性故障，未被消费内容前重试一次
                                            if attempt == 0 and not produced and (response.status_code == 429 or response.status_code >= 500):
                                                logging.warning(f"上游临时故障 {response.status_code}，重试一次: {err_text[:120]}")
                                                await asyncio.sleep(1.5)
                                                continue
                                            raise RuntimeError(f"HTTP {response.status_code}: {err_text[:300]}")

                                        async for line in response.aiter_lines():
                                            if not line or not line.startswith("data: "):
                                                continue
                                            payload = line[6:].strip()
                                            if payload == "[DONE]":
                                                break
                                            try:
                                                jd = json.loads(payload)
                                            except Exception:
                                                continue
                                            # 用量分片通常出现在末尾，此时 choices 为空，必须先于 choices 判断处理
                                            if jd.get("usage"):
                                                usage_info = jd["usage"]
                                            choices = jd.get("choices") or []
                                            if not choices:
                                                continue
                                            delta = choices[0].get("delta") or {}
                                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                                            if reasoning:
                                                reasoning_for_usage += reasoning
                                                produced = True
                                                yield {"type": "reasoning", "text": reasoning}
                                            content = delta.get("content")
                                            if content:
                                                produced = True
                                                full_response_for_log += content
                                                yield {"type": "content", "text": content}
                                break
                            except RuntimeError:
                                raise
                            except Exception as e:
                                # 连接层失败且尚未产出内容时，重试一次
                                if attempt == 0 and not produced:
                                    logging.warning(f"流式请求失败，重试一次: {e}")
                                    continue
                                raise

                        # 统计用量：上游给了就用上游的，没给就按字符估算
                        if usage_info:
                            usage_out = {
                                "prompt_tokens": usage_info.get("prompt_tokens"),
                                "completion_tokens": usage_info.get("completion_tokens"),
                                "total_tokens": usage_info.get("total_tokens"),
                                "reasoning_tokens": (usage_info.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                                "estimated": False,
                            }
                            if usage_out["total_tokens"] is None and usage_out["prompt_tokens"] is not None:
                                usage_out["total_tokens"] = (usage_out["prompt_tokens"] or 0) + (usage_out["completion_tokens"] or 0)
                            if usage_out["reasoning_tokens"] is None and reasoning_for_usage:
                                usage_out["reasoning_tokens"] = self._rough_tokens(reasoning_for_usage)
                        else:
                            usage_out = self._estimate_usage(messages, full_response_for_log, reasoning_for_usage)

                        yield {"type": "usage", "usage": usage_out}

                        self._log_to_markdown(messages, full_response_for_log, model["id"])
                        self._save_mock_data(request_hash, messages, full_response_for_log, is_stream=True)
                    except Exception as e:
                        logging.error(f"Streaming error: {e}")
                        yield {"type": "content", "text": f"Error: {str(e)}"}

                return async_stream_generator()
            else:
                async with self._new_client(model["endpoint"]) as client:
                    response = await client.post(model["endpoint"], headers=headers, json=data)
                    response.raise_for_status()
                    payload_json = response.json()
                    message = payload_json["choices"][0]["message"]
                output_content = message.get("content") or ""
                usage = payload_json.get("usage") or self._estimate_usage(messages, output_content)
                self.last_usage = usage
                self._log_to_markdown(messages, output_content, model["id"])
                self._save_mock_data(request_hash, messages, output_content, is_stream=False)
                return output_content

        except Exception as e:
            logging.error(f"LLM API 调用失败: {e}")
            if stream:
                async def error_gen():
                    yield {"type": "content", "text": f"Error: {str(e)}"}
                return error_gen()
            return f"Error: {str(e)}"

    def _save_mock_data(self, request_hash: str, messages: List[Dict[str, str]], response_content: str, is_stream: bool = False):
        """保存 Mock 数据到本地，同时更新 latest.md。"""
        try:
            md_content = f"# LLM Mock Data\n\n"
            md_content += f"## Metadata\n"
            md_content += f"- Hash: {request_hash}\n"
            md_content += f"- Timestamp: {datetime.now().isoformat()}\n\n"
            md_content += f"---\n\n"

            md_content += f"## Request\n"
            for msg in messages:
                md_content += f"**{msg['role']}**: {msg['content']}\n\n"

            md_content += f"---\n\n"

            md_content += f"## Response\n"
            md_content += f"{response_content}\n\n"

            md_content += f"---\n"

            full_path = os.path.join(self.mock_dir, f"{request_hash}.md")
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(md_content)

            latest_path = os.path.join(self.mock_dir, "latest.md")
            with open(latest_path, "w", encoding="utf-8") as f:
                f.write(md_content)
        except Exception as e:
            logging.error(f"保存 Mock 数据失败: {e}")


llm_client = LLMClient()
