# 媒体接口约定

根路径 /api/v1/media。错误统一为 {error:{code,message}}。请求和响应 no-store，不在 URL 传文件名或正文。单用户本机应用，owner 为 assistant 或实际普通 session_id，排除保留的助理会话和其他非聊天入口。尚未创建的普通会话预检或临时请求允许 owner=new，使用当前已选的有效聊天模型，不允许以 new 保存数据。

- GET /options?owner=... 返回 {model:string,vision_models:string[],transcription_model:string|null,file_extensions:string[]}。model 是当前生效聊天模型，new 为首选。转写模型取 purposes.transcription 里排序第一的已启用且声明 transcription 的模型，无配置则 null。file_extensions 列出带点的小写扩展名，供选择、粘贴和拖入时预检。服务端仍按实际内容校验。
- POST /ask?owner=...，JSON {expected_model:string,question:string,temporary:boolean,file?:{name:string,data:string},id?:string,revision?:number,history?:{question:string,answer:string}[],reread?:boolean,page?:number}。data 是纯 base64。新问题带 file，首问可以空，默认核对时间与事项兼顾概述；普通追问只带 id 和 revision 及问题；临时追问带 file 和 history。page 从 1 开始指定 PDF 页。读取原始图像需 vision。追问优先基于已有问答，用户可选重新读图，文档重用解析结果。返回完整记录 {id:string|null,name:string,revision:number,deleted:boolean,turns:{question:string,answer:string}[],notice:string}，临时 id=null，notice 是解析范围或限制提示。
- 临时 PDF 追问省略 page 时只参考已有问答。若同时指定 reread=true，返回 400 invalid_request，要求明确页码，不解析原件或调用模型。提供 page 会读取指定页。本地应用收到文件不代表本轮将原件发给模型。
- 临时追问的 history 最多 100 轮。客户端从最近一轮开始按 16000 个字符回传完整问答，较早的记录只在窗口保留。若末轮已超出预算，客户端不回传该轮。文本材料按原范围重读，图片需明确勾选重新读图，PDF 需指定页码。此时以空 history 请求新一次材料核对，窗口保留此前问答并提示本轮只依据重读的材料。
- GET /items?owner=... 返回 {items:记录[]}，按最近更新在前。GET /items/{id}/file?owner=... 以附件下载原件。DELETE /items/{id}/file?owner=... 只删原件和解析缓存，DELETE /items/{id}?owner=... 删除整组，成功均 204。删除后不再重新读原件。
- POST /transcribe?expected_model=...，音频二进制、Content-Type 为 audio/webm、audio/ogg 或 audio/mp4，可带 codecs 参数；最大 10 MiB，返回 {text:string}。前端最多录 2 分钟。

问答与转写收到不能编码为 UTF-8 的模型输出时，按 502 media_failed 处理，不保存结果、不转发原文，也不自动换模型重试。

## 兼容截图入口

`POST /api/v1/assistant/screenshot?expected_model=...` 继续接收单张 PNG 或 JPEG 二进制，成功返回 `{"text":"核对结果"}`。此入口不创建附件记录。与附件问答共用尺寸限制、解码、去元数据及只读模型调用，解码后再次校验助理模型。无效图片返回 400 invalid_image。模型已变更返回 409 model_conflict。限流或熔断返回 503 model_unavailable。

## 内部对接

- src/dotclaw/media/extract.py 提供同步 extract(name: str, raw: bytes, page: int | None = None) -> Extracted（解析结果），属性 text: str，image: bytes | None，media_type: str，notice: str；图像是去元信息的 PNG 或 JPEG；不支持、损坏或超限抛出带安全中文提示的 ValueError。原件最大 5 MiB，支持 PNG/JPEG、UTF-8 文本和常见代码、MD、CSV、PDF、DOCX、XLSX；扫描页可选页渲染。上层在线程中执行。
- host.llm_proxy（应用宿主只读属性）提供 await ask_media(model: str, question: str, history: list[tuple[str,str]], text: str, image: bytes | None, media_type: str) -> str；await transcribe_media(model: str, audio: bytes, media_type: str) -> str。模型错误统一抛 dotclaw.llm.media.MediaError（安全媒体错误），属性 status:int、code:str、message:str。dotclaw.llm.media.transcription_model(config) -> str | None。配置沿用 router_config，显式能力，仅固定模型，无工具、重试、降级、重定向或内容诊断。
- 前端 frontend/src/VoiceControls.tsx 导出 VoiceInput（录音组件，接收 active:boolean, disabled:boolean, onInsert:(text:string)=>void）及 ReadAloud（朗读组件，接收 active:boolean, text:string, rendered?:boolean）。以所在会话 key 重置，插入文本须保留已有草稿。录音组件自行请求 /api/v1/media/options?owner=new 获取转写模型，只在用户主动操作时触发。普通回答和助理回答传 rendered=true，从本条已渲染的可见正文取字，附件问答直接使用回答文字。朗读只选 localService=true 的声音，首次没有本机声音时最多等待 2.5 秒，期间可取消。
