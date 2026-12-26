# 媒体接口约定

根路径 /api/v1/media。错误统一为 {error:{code,message}}。请求和响应 no-store，不在 URL 传文件名或正文。单用户本机应用，owner 为 assistant 或实际普通 session_id，排除保留的助理会话和其他非聊天入口。尚未创建的普通会话预检或临时请求允许 owner=new，使用当前已选的有效聊天模型，不允许以 new 保存数据。

- GET /options?owner=... 返回 {model:string,vision_models:string[],transcription_model:string|null}。model 是当前生效聊天模型，new 为首选。转写模型取 purposes.transcription 里排序第一的已启用且声明 transcription 的模型，无配置则 null。
- POST /ask?owner=...，JSON {expected_model:string,question:string,temporary:boolean,file?:{name:string,data:string},id?:string,revision?:number,history?:{question:string,answer:string}[],reread?:boolean,page?:number}。data 是纯 base64。新问题带 file，首问可以空，默认核对时间与事项兼顾概述；普通追问只带 id 和 revision 及问题；临时追问带 file 和 history。page 从 1 开始指定 PDF 页。读取原始图像需 vision。追问优先基于已有问答，用户可选重新读图，文档重用解析结果。返回完整记录 {id:string|null,name:string,revision:number,deleted:boolean,turns:{question:string,answer:string}[],notice:string}，临时 id=null，notice 是解析范围或限制提示。
- GET /items?owner=... 返回 {items:记录[]}，按最近更新在前。GET /items/{id}/file?owner=... 以附件下载原件。DELETE /items/{id}/file?owner=... 只删原件和解析缓存，DELETE /items/{id}?owner=... 删除整组，成功均 204。删除后不再重新读原件。
- POST /transcribe?expected_model=...，音频二进制、Content-Type 为 audio/webm、audio/ogg 或 audio/mp4，可带 codecs 参数；最大 10 MiB，返回 {text:string}。前端最多录 2 分钟。

## 内部对接

- src/dotclaw/media/extract.py 提供同步 extract(name: str, raw: bytes, page: int | None = None) -> Extracted（解析结果），属性 text: str，image: bytes | None，media_type: str，notice: str；图像是去元信息的 PNG 或 JPEG；不支持、损坏或超限抛出带安全中文提示的 ValueError。原件最大 5 MiB，支持 PNG/JPEG、UTF-8 文本和常见代码、MD、CSV、PDF、DOCX、XLSX；扫描页可选页渲染。上层在线程中执行。
- host.llm_proxy（应用宿主只读属性）提供 await ask_media(model: str, question: str, history: list[tuple[str,str]], text: str, image: bytes | None, media_type: str) -> str；await transcribe_media(model: str, audio: bytes, media_type: str) -> str。模型错误统一抛 dotclaw.llm.media.MediaError（安全媒体错误），属性 status:int、code:str、message:str。dotclaw.llm.media.transcription_model(config) -> str | None。配置沿用 router_config，显式能力，仅固定模型，无工具、重试、降级、重定向或内容诊断。
- 前端 frontend/src/VoiceControls.tsx 导出 VoiceInput（录音组件，接收 active:boolean, disabled:boolean, onInsert:(text:string)=>void）及 ReadAloud（朗读组件，接收 active:boolean, text:string）。以所在会话 key 重置，插入文本须保留已有草稿。录音组件自行请求 /api/v1/media/options?owner=new 获取转写模型，只在用户主动操作时触发。朗读使用 localService=true 的声音。
