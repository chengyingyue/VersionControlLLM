from pydantic import BaseModel, Field
from typing import List, Dict, Optional, Any

class Message(BaseModel):
    role: str
    content: str

class LoginRequest(BaseModel):
    user_id: str

class ChatRequest(BaseModel):
    conversation_id: str
    message: str
    model_id: Optional[str] = None
    thinking_mode: Optional[bool] = None

class CreateConversationRequest(BaseModel):
    name: str
    system_prompt: Optional[str] = "You are a helpful AI assistant."

class RewriteRequest(BaseModel):
    conversation_id: str
    index: int  # 要回退到的消息索引
    new_content: str
    role: str = "user"
    model_id: Optional[str] = None
    thinking_mode: Optional[bool] = None

class ForkRequest(BaseModel):
    conversation_id: str
    new_name: str

class RenameRequest(BaseModel):
    conversation_id: str
    new_name: str

class UpdateSystemPromptRequest(BaseModel):
    conversation_id: str
    new_prompt: str

class RollbackRequest(BaseModel):
    conversation_id: str
    index: int

class UpdateConversationContentRequest(BaseModel):
    content: str

class ConversationModelRequest(BaseModel):
    """切换对话所用的大模型与思考模式"""
    model_id: str
    thinking: bool = False

class ConversationNodeResponse(BaseModel):
    id: str
    parent_id: Optional[str]
    messages: List[Message]
    response: str
    timestamp: str
