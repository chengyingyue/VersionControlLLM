import os
import re
import json
import time
import logging
import sys
import asyncio
from typing import AsyncGenerator, List, Dict, Any, Set, Optional

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, PlainTextResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.core.llm_client import llm_client
from app.logic.storage_manager import StorageManager
from app.models.schema import (
    ChatRequest, RewriteRequest, ForkRequest, 
    RollbackRequest, CreateConversationRequest,
    RenameRequest, UpdateSystemPromptRequest,
    LoginRequest, UpdateConversationContentRequest,
    ConversationModelRequest
)

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)

app = FastAPI(title="Version Control LLM Interface (File-per-Conv)")

# 中间件配置
app.add_middleware(
    SessionMiddleware, 
    secret_key="vc-llm-secret-key-v3",
    same_site="lax",
    https_only=False
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 挂载静态文件
STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
if not os.path.exists(STATIC_DIR):
    os.makedirs(STATIC_DIR)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/")
async def read_index():
    """返回前端主页面"""
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return PlainTextResponse("Frontend index.html not found. Please create it in 'static/index.html'.")

# --- Authentication Dependencies ---

WHITELIST_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data/white_list.json")

def is_user_allowed(user_id: str) -> bool:
    """
    读取项目根目录的 white_list.json，校验 user_id 是否在白名单内。
    支持两种格式：
    1) 纯数组: ["user_a", "user_b"]
    2) 包装对象: {"users": ["user_a", "user_b"]}
    """
    try:
        if not os.path.exists(WHITELIST_PATH):
            logging.warning(f"Whitelist file not found: {WHITELIST_PATH}")
            return False
        with open(WHITELIST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            allowed = set(str(x).strip() for x in data)
        elif isinstance(data, dict) and "users" in data:
            allowed = set(str(x).strip() for x in data.get("users", []))
        else:
            allowed = set()
        return user_id.strip() in allowed
    except Exception as e:
        logging.error(f"Failed to read whitelist: {e}")
        return False

async def get_current_user(request: Request) -> str:
    """
    根据 Session 获取当前登录用户 ID。
    
    :param request: FastAPI Request 对象
    :return: 用户 ID
    :raises HTTPException: 如果未登录则返回 401
    """
    user_id = request.session.get("user_id")
    if not user_id:
        # 为了方便调试，如果没有 Session 且处于开发环境，可以返回一个默认值
        # 但在正式 Phase 3 中，我们强制要求登录
        logging.warning("Unauthorized access attempt: No user_id in session")
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user_id

def get_storage(user_id: str = Depends(get_current_user)) -> StorageManager:
    """
    依赖注入：获取当前用户的存储管理器。
    
    :param user_id: 当前登录用户 ID
    :return: StorageManager 实例
    """
    return StorageManager(user_id)

# --- Auth Endpoints ---

@app.post("/api/login")
async def login(request: Request, login_data: LoginRequest):
    """
    用户登录端点。
    
    :param request: FastAPI Request 对象
    :param login_data: 包含 user_id 的登录请求
    :return: 登录成功消息
    """
    user_id = login_data.user_id.strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID cannot be empty")
    if not is_user_allowed(user_id):
        logging.warning(f"Login rejected: user '{user_id}' not in whitelist")
        raise HTTPException(status_code=403, detail="User not whitelisted")
    
    request.session["user_id"] = user_id
    logging.info(f"User logged in: {user_id}")
    return {"message": "Login successful", "user_id": user_id}

@app.post("/api/logout")
async def logout(request: Request):
    """
    用户登出端点。
    """
    user_id = request.session.pop("user_id", None)
    logging.info(f"User logged out: {user_id}")
    return {"message": "Logout successful"}

@app.get("/api/me")
async def get_me(user_id: str = Depends(get_current_user)):
    """
    获取当前登录用户信息。
    """
    return {"user_id": user_id}

# --- Chat Endpoints ---

# 用于跟踪正在运行的任务，支持中止生成
# 格式: { "user_id_conv_id": asyncio.Event }
# 使用 Event 来标记是否需要停止
stop_events: Dict[str, asyncio.Event] = {}

@app.get("/api/conversations")
async def list_conversations(storage: StorageManager = Depends(get_storage)):
    """获取所有对话列表"""
    return storage.list_conversations()

@app.post("/api/conversations")
async def create_conversation(request: CreateConversationRequest, storage: StorageManager = Depends(get_storage)):
    """创建新对话"""
    conv_id = storage.create_conversation(request.name, request.system_prompt)
    return {"id": conv_id}

@app.get("/api/conversations/{conversation_id}")
async def get_history(conversation_id: str, storage: StorageManager = Depends(get_storage)):
    """获取指定对话的历史消息，并附带该对话绑定的模型配置"""
    messages = storage.get_messages(conversation_id)
    metadata = storage.get_metadata(conversation_id)
    if not messages and not metadata:
        raise HTTPException(status_code=404, detail="Conversation not found")
    model_meta = storage.get_model_meta(conversation_id)
    return {
        "messages": messages,
        "model_id": model_meta.get("model_id"),
        "thinking": model_meta.get("thinking", False),
    }

# --- 模型列表与对话级模型设置 ---

@app.get("/api/models")
async def list_models():
    """获取所有可用模型（本地配置 + WorkBuddy models.json）"""
    return {
        "models": llm_client.list_models(),
        "default_model_id": llm_client.default_model_id,
    }

@app.post("/api/models/reload")
async def reload_models():
    """重新扫描模型配置，新增模型后无需重启服务"""
    models = llm_client.reload_models()
    return {"models": models, "default_model_id": llm_client.default_model_id}

@app.put("/api/conversations/{conversation_id}/model")
async def set_conversation_model(
    conversation_id: str,
    request_body: ConversationModelRequest,
    storage: StorageManager = Depends(get_storage),
):
    """切换指定对话使用的大模型 / 思考模式（写入 Frontmatter，持久生效）"""
    if request_body.model_id not in llm_client.models:
        raise HTTPException(status_code=400, detail=f"Unknown model: {request_body.model_id}")
    try:
        storage.set_model_meta(conversation_id, request_body.model_id, bool(request_body.thinking))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "message": "Success",
        "model_id": request_body.model_id,
        "thinking": bool(request_body.thinking),
    }

@app.get("/api/conversations/{conversation_id}/export")
async def export_conversation(conversation_id: str, storage: StorageManager = Depends(get_storage)):
    """导出对话的原始 Markdown 内容（去掉内部 meta 注释，保持可读）"""
    content = storage.get_raw_markdown(conversation_id)
    if not content:
        raise HTTPException(status_code=404, detail="Conversation not found")
    content = re.sub(r"\n?<!--\s*meta\s*\n.*?\n\s*-->\n?", "\n", content, flags=re.DOTALL)
    return PlainTextResponse(content)

@app.post("/api/conversations/rename")
async def rename_conversation(request: RenameRequest, storage: StorageManager = Depends(get_storage)):
    """重命名对话"""
    storage.rename_conversation(request.conversation_id, request.new_name)
    return {"message": "Success"}

@app.post("/api/conversations/system_prompt")
async def update_system_prompt(request: UpdateSystemPromptRequest, storage: StorageManager = Depends(get_storage)):
    """修改对话的 System Prompt"""
    storage.update_system_prompt(request.conversation_id, request.new_prompt)
    return {"message": "Success"}

@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, storage: StorageManager = Depends(get_storage)):
    """删除指定对话"""
    storage.delete_conversation(conversation_id)
    return {"message": "Success"}

@app.put("/api/conversations/{conversation_id}/content")
async def update_conversation_content(
    conversation_id: str,
    request_body: UpdateConversationContentRequest,
    storage: StorageManager = Depends(get_storage)
):
    """更新指定对话的完整 Markdown 内容。"""
    try:
        storage.save_raw_markdown(conversation_id, request_body.content)
        return {"message": "Conversation content updated successfully"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logging.error(f"Error updating conversation content: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/api/chat/stop")
async def stop_chat(conversation_id: str, user_id: str = Depends(get_current_user)):
    """停止正在进行的生成任务"""
    task_key = f"{user_id}_{conversation_id}"
    if task_key in stop_events:
        stop_events[task_key].set()
        return {"message": "Stop signal sent"}
    return {"message": "No active task found"}

def _resolve_model_options(storage: StorageManager, conversation_id: str,
                           model_id: Optional[str], thinking: Optional[bool]):
    """
    决定本次生成用哪个模型、是否开思考。
    优先级：请求参数 > 对话 Frontmatter 里保存的设置 > 全局默认模型。
    """
    stored = storage.get_model_meta(conversation_id)
    final_model_id = model_id or stored.get("model_id") or llm_client.default_model_id
    if final_model_id not in llm_client.models:
        final_model_id = llm_client.default_model_id
    final_thinking = stored.get("thinking", False) if thinking is None else bool(thinking)
    return final_model_id, final_thinking


def _to_api_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """喂给上游前裁掉本地附加字段（如 reasoning），只保留 role/content。"""
    return [{"role": m.get("role", "user"), "content": m.get("content", "")} for m in messages]


async def _call_llm(messages, model_id: str, thinking: bool):
    """
    统一调用入口。兼容测试里替换的 Mock 客户端（其签名不接受 model_id/thinking）。
    """
    payload = _to_api_messages(messages)
    try:
        return await llm_client.chat_completion(
            payload, stream=True, model_id=model_id, thinking=thinking
        )
    except TypeError:
        return await llm_client.chat_completion(payload, stream=True)


def _normalize_chunk(chunk):
    """把流式分片归一化为 (type, text)。兼容返回纯字符串的 Mock 客户端。"""
    if isinstance(chunk, dict):
        return chunk.get("type", "content"), chunk.get("text", "") or ""
    if chunk:
        return "content", str(chunk)
    return None, ""


def _build_call_meta(model_id: str, usage: Dict[str, Any], thinking: bool, elapsed: float) -> Dict[str, Any]:
    """汇总这次调用的元信息，随消息一起落盘，前端据此显示模型与用量。"""
    m = llm_client.models.get(model_id) or {}
    usage = usage or {}
    return {
        "model_id": model_id,
        "model_name": m.get("name") or model_id,
        "thinking": bool(thinking),
        "elapsed": round(elapsed, 1),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "reasoning_tokens": usage.get("reasoning_tokens"),
        "estimated": bool(usage.get("estimated")),
    }


def _sse(payload: Dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _stream_chat(conversation_id: str, messages: List[Dict[str, Any]],
                       model_id: str, thinking: bool, task_key: str,
                       storage: StorageManager) -> AsyncGenerator[str, None]:
    """
    调用模型并流式推给前端，结束时把正文、思考过程与调用信息（模型/token/耗时）一并落盘。
    """
    start = time.time()
    full_response = ""
    full_reasoning = ""
    usage_info: Dict[str, Any] = {}

    try:
        llm_stream = await _call_llm(messages, model_id, thinking)
        async for chunk in llm_stream:
            if stop_events[task_key].is_set():
                logging.info(f"Generation stopped by user for {task_key}")
                yield _sse({"type": "stopped", "content": full_response})
                break

            # 用量分片：独立事件，不进正文
            if isinstance(chunk, dict) and chunk.get("type") == "usage":
                usage_info = dict(chunk.get("usage") or {})
                continue

            ctype, text = _normalize_chunk(chunk)
            if not text:
                continue
            if ctype == "reasoning":
                # 思考过程单独推送，前端折叠展示，不计入正文
                full_reasoning += text
                yield _sse({"type": "reasoning", "content": text})
            else:
                full_response += text
                yield _sse({"type": "delta", "content": text})

        # 上游（或 Mock）没给用量时按字符估算，标注 estimated
        if not usage_info:
            usage_info = llm_client._estimate_usage(messages, full_response, full_reasoning)
        elif usage_info.get("total_tokens") is None:
            usage_info["estimated"] = True

        meta = _build_call_meta(model_id, usage_info, thinking, time.time() - start)
        stopped = stop_events[task_key].is_set()

        final_text = full_response if not stopped else full_response + " [Stopped]"
        storage.append_message(conversation_id, "assistant", final_text,
                               reasoning=full_reasoning, meta=meta)

        if not stopped:
            yield _sse({"type": "complete", "model_id": model_id, "meta": meta})
        else:
            yield _sse({"type": "usage", "meta": meta})

    except Exception as e:
        logging.error(f"Chat error: {e}")
        yield _sse({"type": "error", "message": str(e)})
    finally:
        if task_key in stop_events:
            del stop_events[task_key]


@app.post("/api/chat")
async def chat(request: ChatRequest, user_id: str = Depends(get_current_user), storage: StorageManager = Depends(get_storage)):
    """向对话追加消息并流式生成回复"""
    messages = storage.get_messages(request.conversation_id)
    if not messages:
        raise HTTPException(status_code=404, detail="Conversation not found")

    model_id, thinking = _resolve_model_options(
        storage, request.conversation_id, request.model_id, request.thinking_mode
    )

    storage.append_message(request.conversation_id, "user", request.message)
    updated_messages = storage.get_messages(request.conversation_id)

    task_key = f"{user_id}_{request.conversation_id}"
    stop_events[task_key] = asyncio.Event()

    return StreamingResponse(
        _stream_chat(request.conversation_id, updated_messages, model_id, thinking,
                     task_key, storage),
        media_type="text/event-stream",
    )

@app.post("/api/fork")
async def fork(request: ForkRequest, storage: StorageManager = Depends(get_storage)):
    """复制对话文件"""
    try:
        new_id = storage.fork_conversation(request.conversation_id, request.new_name)
        return {"id": new_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/rollback")
async def rollback(request: RollbackRequest, storage: StorageManager = Depends(get_storage)):
    """回退到指定消息索引"""
    try:
        storage.rollback_to(request.conversation_id, request.index)
        return {"message": "Success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/rewrite")
async def rewrite(request: RewriteRequest, user_id: str = Depends(get_current_user), storage: StorageManager = Depends(get_storage)):
    """重写历史并重新开始生成"""
    storage.rollback_to(request.conversation_id, request.index - 1)
    storage.append_message(request.conversation_id, request.role, request.new_content)
    updated_messages = storage.get_messages(request.conversation_id)
    
    model_id, thinking = _resolve_model_options(
        storage, request.conversation_id, request.model_id, request.thinking_mode
    )

    task_key = f"{user_id}_{request.conversation_id}"
    stop_events[task_key] = asyncio.Event()

    return StreamingResponse(
        _stream_chat(request.conversation_id, updated_messages, model_id, thinking,
                     task_key, storage),
        media_type="text/event-stream",
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
