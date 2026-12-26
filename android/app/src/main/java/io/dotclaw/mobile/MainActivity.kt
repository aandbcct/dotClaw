package io.dotclaw.mobile

import android.app.Application
import android.app.KeyguardManager
import android.net.ConnectivityManager
import android.net.Network
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.view.View
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.activity.SystemBarStyle
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.List
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.viewModelScope

class MainActivity : ComponentActivity() {
    private val model by viewModels<MobileModel>()
    private val connectivity by lazy { getSystemService(ConnectivityManager::class.java)!! }
    private var activeNetwork: Network? = null
    private val changes = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            if (network == activeNetwork) return
            activeNetwork = network
            model.client.networkChanged()
        }

        override fun onLost(network: Network) {
            if (activeNetwork != network) return
            activeNetwork = null
            model.client.networkChanged()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        window.decorView.importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
        enableEdgeToEdge(statusBarStyle = SystemBarStyle.light(0, 0),
            navigationBarStyle = SystemBarStyle.light(0, 0x66000000))
        setContent {
            MaterialTheme(colorScheme = palette) {
                val state by model.client.states.collectAsState()
                Surface(color = palette.background, modifier = Modifier.fillMaxSize()) {
                    App(state, model.client)
                }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        activeNetwork = connectivity.activeNetwork
        connectivity.registerDefaultNetworkCallback(changes, Handler(Looper.getMainLooper()))
        model.client.resume()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && lifecycle.currentState == Lifecycle.State.RESUMED) model.client.resume()
    }

    override fun onPause() {
        connectivity.unregisterNetworkCallback(changes)
        model.client.pause()
        super.onPause()
    }
}

internal class MobileModel(app: Application) : AndroidViewModel(app) {
    private val lock = app.getSystemService(KeyguardManager::class.java)!!
    private val power = app.getSystemService(PowerManager::class.java)!!
    val client = Client(viewModelScope, EncryptedStore(app), { power.isInteractive && !lock.isKeyguardLocked })
}

internal val palette = lightColorScheme(
    primary = Color(0xFF006956), onPrimary = Color.White, primaryContainer = Color(0xFFCEF3E6),
    onPrimaryContainer = Color(0xFF06493F), background = Color(0xFFF5F7F6),
    onBackground = Color(0xFF172721), surface = Color.White, onSurface = Color(0xFF172721),
    onSurfaceVariant = Color(0xFF586963), surfaceVariant = Color(0xFFE9EFEC),
    outlineVariant = Color(0xFFDBE4E0), secondaryContainer = Color(0xFFE2EEFA),
    onSecondaryContainer = Color(0xFF1E4666), error = Color(0xFFA03D2B),
)

@Composable
private fun App(ui: UiState, client: Client) {
    val paired = ui.local?.active == true
    BackHandler(enabled = paired && (ui.stack.size > 1 || ui.route.screen != Screen.CHAT)) {
        if (ui.stack.size > 1) client.back() else client.tab(Screen.CHAT)
    }
    Box(Modifier.fillMaxSize().safeDrawingPadding().imePadding(), contentAlignment = Alignment.TopCenter) {
        Column(Modifier.widthIn(max = 720.dp).fillMaxSize()) {
            if (paired && ui.foreground) TopBar(ui, client)
            if (ui.loading || ui.writing) LinearProgressIndicator(Modifier.fillMaxWidth().height(2.dp))
            else Spacer(Modifier.height(2.dp))
            if (ui.foreground) {
                if (ui.failedStorage) {
                    var confirmErase by remember { mutableStateOf(false) }
                    val failure = when {
                        !ui.ready -> "无法读取加密资料，需清除后重新配对"
                        ui.local == null -> "清除失败，请重试"
                        else -> "加密保存失败，已暂停发送"
                    }
                    Banner(failure, if (ui.ready) "重试" else "清除") {
                        if (ui.ready) client.saveAgain() else confirmErase = true
                    }
                    if (confirmErase) Confirm("清除本机资料？", "无法读取的草稿、待核对请求和凭证将被删除。请先回电脑核对原运行。衔接新设备前需撤销旧绑定。",
                        "确认清除", { confirmErase = false }) { client.forget() }
                }
                if (ui.local != null && !ui.online && ui.connection != null && !ui.failedStorage) {
                    Banner(ui.connection + (ui.local.syncedAt?.let { " · 上次同步 ${stamp(it)}" } ?: ""), "重连") {
                        client.refresh(true)
                    }
                }
                ui.notice?.let { Banner(it, "知道了", tint = palette.secondaryContainer) { client.dismiss() } }
            }
            if (!paired) {
                Pairing(ui, client)
            } else if (ui.foreground) {
                Box(Modifier.weight(1f).fillMaxWidth()) {
                    key(ui.route.screen, ui.route.id) {
                        when {
                            ui.route.screen == Screen.CHAT -> Chat(ui, client)
                            ui.route.screen == Screen.DEVICE -> Device(ui, client)
                            !ui.online && ui.route.screen == Screen.TASKS -> CachedTasks(ui.local!!, client)
                            !ui.online -> Empty("等待连接", "重新连接后会核对当前页面。离线时仍可在助理页起草。")
                            ui.page == null -> Empty("正在读取", "从已配对的电脑同步内容")
                            else -> DetailPages(ui, client, ui.page)
                        }
                    }
                }
                if (WindowInsets.ime.getBottom(androidx.compose.ui.platform.LocalDensity.current) == 0) {
                    Tabs(ui, client)
                }
            }
        }
    }
}

@Composable
private fun TopBar(ui: UiState, client: Client) {
    Row(Modifier.fillMaxWidth().heightIn(min = 58.dp).padding(horizontal = 10.dp),
        verticalAlignment = Alignment.CenterVertically) {
        if (ui.stack.size > 1) IconButton(onClick = client::back, enabled = !ui.writing) {
            Icon(Icons.AutoMirrored.Filled.ArrowBack, "返回")
        } else Spacer(Modifier.width(8.dp))
        Text(ui.route.screen.title, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold)
        Spacer(Modifier.width(12.dp))
        Box(Modifier.size(7.dp).background(if (ui.online) palette.primary else Color(0xFFBD7834), CircleShape))
        Spacer(Modifier.width(6.dp))
        Meta(if (ui.online) "已连接" else if (ui.loading) "连接中" else "离线")
        Spacer(Modifier.weight(1f))
        if (ui.route.screen == Screen.CHAT) {
            TextButton({ client.open(Screen.HISTORY) }, enabled = ui.online && !ui.writing) { Text("历史") }
        }
        IconButton({ client.refresh(true) }, enabled = !ui.loading && !ui.writing) {
            Icon(Icons.Default.Refresh, "重新同步", tint = palette.onSurfaceVariant)
        }
    }
}

@Composable
private fun Tabs(ui: UiState, client: Client) {
    val tabs = listOf(Screen.CHAT to Icons.Default.Face, Screen.TASKS to Icons.AutoMirrored.Filled.List,
        Screen.FEED to Icons.Default.Notifications, Screen.DEVICE to Icons.Default.Settings)
    HorizontalDivider(color = palette.outlineVariant)
    Row(Modifier.background(palette.surface).fillMaxWidth()) {
        tabs.forEach { (tab, icon) ->
            val selected = ui.stack.first().screen == tab
            val tint = if (selected) palette.primary else palette.onSurfaceVariant
            Column(Modifier.weight(1f).clickable(enabled = !ui.writing) { client.tab(tab) }
                .padding(vertical = 7.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                Box(Modifier.background(if (selected) palette.primaryContainer else Color.Transparent,
                    CircleShape).padding(vertical = 3.dp, horizontal = 17.dp)) {
                    BadgedBox(badge = {
                        if (tab == Screen.FEED && ui.unread > 0) Badge { Text(if (ui.unread > 99) "99+" else ui.unread.toString()) }
                    }) { Icon(icon, null, tint = tint, modifier = Modifier.size(22.dp)) }
                }
                Text(tab.title, color = tint, style = MaterialTheme.typography.labelMedium,
                    fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal)
            }
        }
    }
}

@Composable
internal fun Banner(text: String, button: String, tint: Color = Color(0xFFFFECCF), action: () -> Unit) {
    Row(Modifier.fillMaxWidth().background(tint).padding(start = 16.dp, end = 4.dp),
        verticalAlignment = Alignment.CenterVertically) {
        Text(text, Modifier.weight(1f), style = MaterialTheme.typography.bodySmall, color = palette.onSurface)
        TextButton(action) { Text(button) }
    }
}

@Composable
internal fun Panel(
    modifier: Modifier = Modifier, tint: Color = palette.surface, onClick: (() -> Unit)? = null,
    content: @Composable ColumnScope.() -> Unit,
) {
    Surface(modifier.fillMaxWidth(), shape = RoundedCornerShape(18.dp), color = tint) {
        Column(Modifier.then(if (onClick == null) Modifier else Modifier.clickable(onClick = onClick))
            .padding(horizontal = 16.dp, vertical = 13.dp), verticalArrangement = Arrangement.spacedBy(6.dp), content = content)
    }
}

@Composable
internal fun Heading(text: String) {
    Text(text, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
}

@Composable
internal fun Meta(text: String) {
    Text(text, style = MaterialTheme.typography.bodySmall, color = palette.onSurfaceVariant)
}

@Composable
internal fun Empty(title: String, hint: String) {
    Column(Modifier.fillMaxWidth().padding(horizontal = 28.dp, vertical = 36.dp),
        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Heading(title)
        Meta(hint)
    }
}

@Composable
internal fun Link(text: String, action: () -> Unit) {
    TextButton(action, contentPadding = PaddingValues(horizontal = 2.dp)) {
        Text(text, maxLines = 3, overflow = TextOverflow.Ellipsis)
    }
}

@Composable
internal fun Confirm(title: String, description: String, button: String, cancel: () -> Unit, action: () -> Unit) {
    AlertDialog(onDismissRequest = cancel, title = { Text(title) }, text = { Text(description) },
        dismissButton = { TextButton(cancel) { Text("返回") } },
        confirmButton = { Button(onClick = { cancel(); action() }) { Text(button) } })
}
