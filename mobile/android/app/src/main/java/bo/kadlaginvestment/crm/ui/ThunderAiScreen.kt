package bo.kadlaginvestment.crm.ui

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.speech.RecognizerIntent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.AddComment
import androidx.compose.material.icons.filled.AutoAwesome
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.EditNote
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.withLink
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import bo.kadlaginvestment.crm.net.ApiClient
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject

/**
 * The conversation, kept for the app session (not the screen): tapping a link
 * in an answer opens another screen, and coming back must not wipe the chat.
 * The server is stateless — each question posts the visible history, exactly
 * as the web chat does (clients/views/thunder.py).
 */
object ThunderChat {
    val turns = mutableStateListOf<Turn>()
    var busy by mutableStateOf(false)
}

/** A change the bot drafted. Nothing is saved until Confirm (services/assistant.py). */
data class Draft(
    val token: String, val title: String, val lines: List<String>,
    val state: String = "pending",          // pending → saving → done | cancelled
    val result: String = "", val url: String = "", val error: String = "",
)

data class Turn(val role: String, val text: String, val drafts: List<Draft> = emptyList()) {
    /** What the bot is told happened to its drafts — the web chat sends the same words. */
    fun forServer(): String = text + drafts.joinToString("") { d ->
        "\n[${d.title}: " + when (d.state) {
            "done" -> "confirmed — ${d.result}"
            "cancelled" -> "cancelled by the user"
            else -> "not confirmed yet"
        } + "]"
    }
}

private val EXAMPLES = listOf(
    "Drive link for ", "Task updates on ", "Create a task for ", "Health renewals due this month",
    "Who sold the most life insurance this FY?", "Overdue tasks of my team",
)

/**
 * Thunder AI — admins ask the CRM in plain words (and by voice). Same backend
 * as the web chat: /clients/api/app/thunder/ask/ is the web view under the app
 * prefix, so answers, limits and the audit trail are identical.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun ThunderAiScreen(
    modifier: Modifier = Modifier,
    onBack: () -> Unit,
    onSessionExpired: () -> Unit,
    onOpenLink: (String) -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var input by rememberSaveable { mutableStateOf("") }
    val turns = ThunderChat.turns
    val listState = rememberLazyListState()

    LaunchedEffect(turns.size, ThunderChat.busy) {
        val last = turns.size - 1 + (if (ThunderChat.busy) 1 else 0)
        if (last >= 0) listState.animateScrollToItem(last)
    }

    val openLink: (String) -> Unit = { url ->
        if (url.startsWith("https://")) {
            try {
                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
            } catch (_: ActivityNotFoundException) {
                AppMessage.show("No app on this phone can open that link")
            }
        } else onOpenLink(url)
    }

    fun send(raw: String) {
        val question = raw.trim()
        if (question.isEmpty() || ThunderChat.busy) return
        turns.add(Turn("user", question))
        input = ""
        ThunderChat.busy = true
        scope.launch {
            var answered = false
            try {
                val history = JSONArray()
                turns.forEach { t -> history.put(JSONObject().put("role", t.role).put("text", t.forServer())) }
                when (val r = ApiClient.post(
                    "/clients/api/app/thunder/ask/",
                    JSONObject().put("messages", history),
                    readTimeoutMs = 60000,
                )) {
                    is ApiClient.Result.Ok -> {
                        val cards = r.json.optJSONArray("actions") ?: JSONArray()
                        val drafts = (0 until cards.length()).map { i ->
                            val c = cards.getJSONObject(i)
                            val lines = c.optJSONArray("lines") ?: JSONArray()
                            Draft(c.optString("token"), c.optString("title"),
                                  (0 until lines.length()).map { lines.optString(it) })
                        }
                        turns.add(Turn("assistant", r.json.optString("reply"), drafts))
                        answered = true
                    }
                    is ApiClient.Result.Error -> AppMessage.show(r.message)
                    ApiClient.Result.NotLoggedIn -> onSessionExpired()
                }
            } finally {
                // Unanswered: take the question back off the chat and hand it
                // back to the box, so it can be sent again as it was.
                if (!answered) {
                    turns.removeLastOrNull()
                    if (input.isBlank()) input = question
                }
                ThunderChat.busy = false
            }
        }
    }

    fun updateDraft(turn: Int, idx: Int, change: (Draft) -> Draft) {
        val t = turns.getOrNull(turn) ?: return
        turns[turn] = t.copy(drafts = t.drafts.mapIndexed { k, d -> if (k == idx) change(d) else d })
    }

    fun confirm(turn: Int, idx: Int) {
        val d = turns.getOrNull(turn)?.drafts?.getOrNull(idx) ?: return
        if (d.state != "pending") return
        updateDraft(turn, idx) { it.copy(state = "saving", error = "") }
        scope.launch {
            // Never queued offline: a replayed Confirm is refused server-side anyway.
            when (val r = ApiClient.post("/clients/api/app/thunder/act/", JSONObject().put("token", d.token))) {
                is ApiClient.Result.Ok -> updateDraft(turn, idx) {
                    it.copy(state = "done", result = r.json.optString("message"), url = r.json.optString("url"))
                }
                is ApiClient.Result.Error -> updateDraft(turn, idx) { it.copy(state = "pending", error = r.message) }
                ApiClient.Result.NotLoggedIn -> onSessionExpired()
            }
        }
    }

    // The phone's own speech recogniser (Google's on most phones). No
    // RECORD_AUDIO permission: the recogniser app holds the mic, not us.
    // Dictates into the box rather than sending — a misheard client name
    // should be fixable first.
    val speech = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        val said = res.data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()
        if (res.resultCode == Activity.RESULT_OK && !said.isNullOrBlank()) {
            input = listOf(input.trim(), said.trim()).filter { it.isNotEmpty() }.joinToString(" ")
        }
    }
    val listen = {
        try {
            speech.launch(
                Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
                    .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                    .putExtra(RecognizerIntent.EXTRA_LANGUAGE, "en-IN")
                    .putExtra(RecognizerIntent.EXTRA_PROMPT, "Ask Thunder AI")
            )
        } catch (_: ActivityNotFoundException) {
            AppMessage.show("Voice input isn't available on this phone")
        }
    }

    Column(modifier.fillMaxSize()) {
        ScreenHeader(
            "Thunder AI",
            modifier = Modifier.padding(horizontal = rdp(4)),
            onBack = onBack,
            actions = {
                if (turns.isNotEmpty()) {
                    IconButton(onClick = { if (!ThunderChat.busy) turns.clear() }) {
                        Icon(Icons.Filled.AddComment, contentDescription = "New chat")
                    }
                }
            },
        )

        if (turns.isEmpty()) {
            Column(
                Modifier.weight(1f).fillMaxWidth().padding(horizontal = rdp(24)),
                verticalArrangement = Arrangement.Center,
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                Box(
                    Modifier.size(rdp(56)).background(MaterialTheme.colorScheme.primary, CircleShape),
                    contentAlignment = Alignment.Center,
                ) {
                    Icon(Icons.Filled.AutoAwesome, null, tint = MaterialTheme.colorScheme.onPrimary,
                         modifier = Modifier.size(rdp(28)))
                }
                Text("Ask me anything about your book", fontSize = rsp(18), fontWeight = FontWeight.Bold,
                     textAlign = TextAlign.Center, modifier = Modifier.padding(top = rdp(12)))
                Text("Clients, policies, renewals, tasks, sales, leads, team — read live. Tap the mic to speak.",
                     fontSize = rsp(13), color = MaterialTheme.colorScheme.onSurfaceVariant,
                     textAlign = TextAlign.Center, modifier = Modifier.padding(top = rdp(4), bottom = rdp(12)))
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(rdp(8), Alignment.CenterHorizontally),
                ) {
                    EXAMPLES.forEach { q ->
                        AssistChip(
                            // Questions ending in a space need a name: finish them in the box.
                            onClick = { if (q.endsWith(" ")) input = q else send(q) },
                            label = { Text(if (q.endsWith(" ")) q.trim() + "…" else q, fontSize = rsp(13)) },
                        )
                    }
                }
            }
        } else {
            LazyColumn(
                Modifier.weight(1f).fillMaxWidth(),
                state = listState,
                contentPadding = androidx.compose.foundation.layout.PaddingValues(rdp(12)),
                verticalArrangement = Arrangement.spacedBy(rdp(8)),
            ) {
                itemsIndexed(turns) { i, t ->
                    Column(verticalArrangement = Arrangement.spacedBy(rdp(8))) {
                        Bubble(t.role, t.text, openLink)
                        t.drafts.forEachIndexed { j, d ->
                            DraftCard(d, onConfirm = { confirm(i, j) },
                                      onCancel = { updateDraft(i, j) { it.copy(state = "cancelled") } },
                                      onOpen = openLink)
                        }
                    }
                }
                if (ThunderChat.busy) item { Thinking() }
            }
        }

        Row(
            Modifier.fillMaxWidth().padding(horizontal = rdp(8), vertical = rdp(6)),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(rdp(4)),
        ) {
            OutlinedTextField(
                value = input,
                onValueChange = { input = it },
                placeholder = { Text("Ask, or tell it to create a task…", fontSize = rsp(14)) },
                maxLines = 4,
                shape = RoundedCornerShape(rdp(24)),
                modifier = Modifier.weight(1f),
            )
            IconButton(onClick = listen, enabled = !ThunderChat.busy) {
                Icon(Icons.Filled.Mic, contentDescription = "Speak your question")
            }
            FilledIconButton(onClick = { send(input) }, enabled = input.isNotBlank() && !ThunderChat.busy) {
                Icon(Icons.AutoMirrored.Filled.Send, contentDescription = "Send")
            }
        }
    }
}

@Composable
private fun Bubble(role: String, text: String, onLink: (String) -> Unit) {
    val mine = role == "user"
    val scheme = MaterialTheme.colorScheme
    Box(Modifier.fillMaxWidth(), contentAlignment = if (mine) Alignment.CenterEnd else Alignment.CenterStart) {
        Surface(
            color = if (mine) scheme.primary else scheme.surfaceVariant,
            contentColor = if (mine) scheme.onPrimary else scheme.onSurfaceVariant,
            shape = RoundedCornerShape(
                topStart = rdp(16), topEnd = rdp(16),
                bottomStart = if (mine) rdp(16) else rdp(4), bottomEnd = if (mine) rdp(4) else rdp(16),
            ),
            modifier = Modifier.widthIn(max = rdp(320)),
        ) {
            Text(
                if (mine) AnnotatedString(text) else markdown(text, scheme.primary, onLink),
                fontSize = rsp(14),
                modifier = Modifier.padding(horizontal = rdp(12), vertical = rdp(8)),
            )
        }
    }
}

@Composable
private fun DraftCard(d: Draft, onConfirm: () -> Unit, onCancel: () -> Unit, onOpen: (String) -> Unit) {
    val scheme = MaterialTheme.colorScheme
    Surface(
        shape = RoundedCornerShape(rdp(14)),
        border = BorderStroke(1.dp, scheme.primary),
        modifier = Modifier.fillMaxWidth(0.92f),
    ) {
        Column(Modifier.padding(rdp(12)), verticalArrangement = Arrangement.spacedBy(rdp(2))) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(Icons.Filled.EditNote, null, tint = scheme.primary, modifier = Modifier.size(rdp(18)))
                Text(d.title, fontSize = rsp(14), fontWeight = FontWeight.Bold, color = scheme.primary,
                     modifier = Modifier.padding(start = rdp(6)))
            }
            d.lines.forEach { Text(it, fontSize = rsp(13)) }
            when (d.state) {
                "done" -> Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.padding(top = rdp(6))) {
                    Icon(Icons.Filled.CheckCircle, null, tint = Color(0xFF15803D), modifier = Modifier.size(rdp(18)))
                    Text(d.result, fontSize = rsp(13), fontWeight = FontWeight.SemiBold, color = Color(0xFF15803D),
                         modifier = Modifier.padding(start = rdp(6)).weight(1f))
                    if (d.url.isNotEmpty()) TextButton(onClick = { onOpen(d.url) }) { Text("Open") }
                }
                "cancelled" -> Text("Cancelled — nothing was saved", fontSize = rsp(13),
                                    color = scheme.onSurfaceVariant, modifier = Modifier.padding(top = rdp(6)))
                else -> {
                    Row(horizontalArrangement = Arrangement.spacedBy(rdp(8)), modifier = Modifier.padding(top = rdp(6))) {
                        Button(onClick = onConfirm, enabled = d.state == "pending") {
                            Text(if (d.state == "saving") "Saving…" else "Confirm")
                        }
                        OutlinedButton(onClick = onCancel, enabled = d.state == "pending") { Text("Cancel") }
                    }
                    if (d.error.isNotEmpty()) Text(d.error, fontSize = rsp(12), color = scheme.error)
                }
            }
        }
    }
}

@Composable
private fun Thinking() {
    Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.padding(start = rdp(4))) {
        CircularProgressIndicator(strokeWidth = 2.dp, modifier = Modifier.size(rdp(16)))
        Text("Looking it up…", fontSize = rsp(13), color = MaterialTheme.colorScheme.onSurfaceVariant,
             modifier = Modifier.padding(start = rdp(8)))
    }
}

// The markdown the assistant is told to write: bullets, **bold**, [text](url).
// Only in-app paths and https links become links (same rule as the web chat).
private val TOKEN = Regex("""\[([^\]]+)]\(((?:/(?![/\\])|https://)[^\s)]*)\)|\*\*([^*]+)\*\*""")
private val BULLET = Regex("""^\s*[-*•] """)

internal fun markdown(text: String, linkColor: Color, onLink: (String) -> Unit): AnnotatedString =
    buildAnnotatedString {
        text.trim().lines().forEachIndexed { i, raw ->
            if (i > 0) append("\n")
            inline(BULLET.replace(raw, "• "), linkColor, onLink)
        }
    }

// Bold may wrap a link (**[Task](/clients/tasks/9/)**), so bold recurses.
private fun AnnotatedString.Builder.inline(line: String, linkColor: Color, onLink: (String) -> Unit) {
    var pos = 0
    for (m in TOKEN.findAll(line)) {
        append(line.substring(pos, m.range.first))
        val (label, url, bold) = m.destructured
        if (url.isNotEmpty()) {
            val style = TextLinkStyles(SpanStyle(color = linkColor, fontWeight = FontWeight.SemiBold,
                                                 textDecoration = TextDecoration.Underline))
            withLink(LinkAnnotation.Clickable(url, style) { onLink(url) }) { append(label.replace("**", "")) }
        } else {
            withStyle(SpanStyle(fontWeight = FontWeight.Bold)) { inline(bold, linkColor, onLink) }
        }
        pos = m.range.last + 1
    }
    append(line.substring(pos))
}
