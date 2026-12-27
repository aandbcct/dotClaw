"""Web 服务和桌面连接共用的只读握手契约，不装配本地业务宿主。"""

from pydantic import BaseModel


class AgentOptionResponse(BaseModel):
    """新建会话可选的 Agent 摘要。"""

    id: str
    name: str
    description: str


class WorkspaceOptionsResponse(BaseModel):
    """GUI 新建会话所需的静态选项。"""

    agents: list[AgentOptionResponse]
    models: list[str]
    default_agent_id: str
    default_model: str
