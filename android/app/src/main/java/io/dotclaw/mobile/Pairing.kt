package io.dotclaw.mobile

import android.Manifest
import android.content.pm.PackageManager
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.border
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import com.google.gson.JsonParseException
import com.google.zxing.BarcodeFormat
import com.journeyapps.barcodescanner.BarcodeView
import com.journeyapps.barcodescanner.CameraPreview
import com.journeyapps.barcodescanner.DefaultDecoderFactory

@Composable
internal fun Pairing(ui: UiState, client: Client) {
    val context = LocalContext.current
    var scan by remember { mutableStateOf(false) }
    var problem by remember { mutableStateOf<String?>(null) }
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        scan = granted
        if (!granted) problem = "相机权限未开启，可以粘贴配对码"
    }
    if (!ui.foreground || !ui.ready) return
    var pasted by remember { mutableStateOf("") }
    var manual by remember { mutableStateOf(false) }
    var invitation by remember { mutableStateOf<Invitation?>(null) }

    fun parse(text: String) {
        scan = false
        pasted = ""
        problem = null
        invitation = try {
            parseInvitation(text)
        } catch (e: ProtocolError) {
            problem = e.hint
            null
        } catch (_: JsonParseException) {
            problem = "无法识别配对码，请使用电脑设置页生成的完整内容"
            null
        }
    }

    BackHandler(scan || manual || invitation != null) {
        scan = false
        manual = false
        pasted = ""
        invitation = null
    }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Spacer(Modifier.height(12.dp))
        Image(painterResource(R.drawable.ic_claw), "dotClaw", Modifier.size(46.dp))
        Text(if (ui.local == null) "连接你的电脑" else "在电脑上确认",
            style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold)
        if (ui.local != null) {
            Panel {
                Meta(ui.local.host.url)
                if (ui.code != null) {
                    Text(ui.code.chunked(3).joinToString("  "), style = MaterialTheme.typography.displaySmall,
                        fontWeight = FontWeight.SemiBold, color = palette.primary)
                    Text("仅在两端核对码一致时，确认这台 Android 手机。")
                } else Text("正在核对申请。若电脑未收到，请重新查询后再决定是否取消。")
            }
            Button({ client.refresh(true) }, Modifier.fillMaxWidth(), enabled = !ui.writing && !ui.loading) {
                Text("查询配对状态")
            }
            OutlinedButton({ client.forget("已清除本机申请，请在电脑上取消邀请") },
                Modifier.fillMaxWidth(), enabled = !ui.writing) { Text("取消本次配对") }
            return@Column
        }
        Text("在同一局域网内，打开电脑端的手机访问设置，生成一次性配对码。")
        Panel(tint = palette.primaryContainer) {
            Heading("授权前请核对")
            Text("手机可以查看个人助理历史，以你的身份发送消息并触发现有工具。免审批操作可能直接生效。",
                style = MaterialTheme.typography.bodyMedium)
            Text("可随时在电脑上撤销。离线手机无法立即擦除本地资料。", style = MaterialTheme.typography.bodyMedium)
        }
        problem?.let { Text(it, color = palette.error) }
        val target = invitation
        when {
            target != null -> {
                Panel {
                    Heading("核对连接地址")
                    Text(target.host.url)
                    Meta("主机编号  ${target.host.id}")
                    Meta("公钥指纹  ${target.host.pin.chunked(8).joinToString(" ")}")
                }
                Button({
                    invitation = null
                    manual = false
                    client.pair(target)
                }, Modifier.fillMaxWidth(), enabled = !ui.writing && !ui.failedStorage) { Text("接受授权范围并申请配对") }
                TextButton({ invitation = null }) { Text("重新选择") }
            }
            scan -> {
                Meta("请将电脑上的二维码放在取景框中央")
                Scanner(onCode = ::parse, onError = {
                    scan = false
                    problem = "无法使用相机，请检查权限或粘贴配对码"
                })
                TextButton({ scan = false }) { Text("关闭相机") }
            }
            manual -> {
                OutlinedTextField(
                    pasted, { pasted = it }, label = { Text("粘贴完整配对码") },
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                    modifier = Modifier.fillMaxWidth(), maxLines = 3,
                )
                Button({ parse(pasted) }, Modifier.fillMaxWidth(), enabled = pasted.isNotBlank()) { Text("核对地址") }
                TextButton({ manual = false; pasted = "" }) { Text("改用相机") }
            }
            else -> {
                Button({
                    problem = null
                    if (context.checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
                        scan = true
                    } else permission.launch(Manifest.permission.CAMERA)
                }, Modifier.fillMaxWidth().heightIn(min = 50.dp), enabled = !ui.writing) { Text("扫描二维码") }
                OutlinedButton({ manual = true }, Modifier.fillMaxWidth()) { Text("粘贴配对码") }
            }
        }
    }
}

@Composable
private fun Scanner(onCode: (String) -> Unit, onError: () -> Unit) {
    val context = LocalContext.current
    val scanner = remember {
        BarcodeView(context).apply {
            decoderFactory = DefaultDecoderFactory(listOf(BarcodeFormat.QR_CODE))
            addStateListener(object : CameraPreview.StateListener {
                override fun previewSized() = Unit
                override fun previewStarted() = Unit
                override fun previewStopped() = Unit
                override fun cameraClosed() = Unit
                override fun cameraError(error: Exception) = onError()
            })
        }
    }
    Box(Modifier.fillMaxWidth().height(300.dp), contentAlignment = Alignment.Center) {
        AndroidView(factory = { scanner }, modifier = Modifier.fillMaxSize())
        Box(Modifier.size(218.dp).border(2.dp, Color.White, RoundedCornerShape(12.dp)))
    }
    DisposableEffect(scanner) {
        scanner.decodeSingle { onCode(it.text) }
        scanner.resume()
        onDispose {
            scanner.stopDecoding()
            scanner.pause()
        }
    }
}

@Composable
internal fun Device(ui: UiState, client: Client) {
    val local = ui.local!!
    var forget by remember { mutableStateOf(false) }
    Column(Modifier.verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Panel(tint = palette.primaryContainer) {
            Heading(if (ui.online) "已连接到电脑" else "已绑定 · 等待连接")
            Text(local.host.url)
            Meta("最近同步  ${stamp(local.syncedAt)}")
        }
        Panel {
            Heading("访问状态")
            Text("电脑调度  ${when (ui.host?.scheduler) { true -> "已开启"; false -> "已关闭"; null -> "等待核对" }}")
            Text("此版本仅前台同步，未接入锁屏推送")
            Meta("离开局域网后可编辑草稿、查看有限缓存。重新连接不会自动发送。")
            Link("立即核对连接") { client.refresh(true) }
        }
        Panel {
            Heading("身份信息")
            Meta("主机编号")
            Text(local.host.id, style = MaterialTheme.typography.bodyMedium)
            Meta("设备编号")
            Text(local.deviceId!!, style = MaterialTheme.typography.bodyMedium)
            Meta("固定公钥指纹 · SHA-256")
            Text(local.host.pin.chunked(8).joinToString(" "), style = MaterialTheme.typography.bodySmall)
        }
        Panel {
            Heading("设备与隐私")
            Meta("历史、动态正文和审批详情仅在前台查看。草稿、待核对请求与最近一页事务摘要加密保存在本机。")
            TextButton({ forget = true }, enabled = !ui.writing) { Text("清除本机绑定", color = palette.error) }
        }
    }
    if (forget) Confirm("清除本机资料？", "凭证、草稿、待核对请求和缓存将一并删除。电脑上已接收的操作仍会继续。换机前请回电脑撤销此设备。",
        "确认清除", { forget = false }) { client.forget() }
}
