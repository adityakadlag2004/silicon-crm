package bo.kadlaginvestment.crm.ui

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.speech.RecognizerIntent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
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
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material3.AssistChip
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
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
    val turns = mutableStateListOf<Pair<String, String>>()   // role ("user"/"assistant") to text
    var busy by mutableStateOf(false)
}

private val EXAMPLES = listOf(
    "Drive link for ", "Task updates on ", "Health renewals due this month",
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
        turns.add("user" to question)
        input = ""
        ThunderChat.busy = true
        scope.launch {
            var answered = false
            try {
                val history = JSONArray()
                turns.forEach { (role, text) -> history.put(JSONObject().put("role", role).put("text", text)) }
                when (val r = ApiClient.post(
                    "/clients/api/app/thunder/ask/",
                    JSONObject().put("messages", history),
                    readTimeoutMs = 60000,
                )) {
                    is ApiClient.Result.Ok -> {
                        turns.add("assistant" to r.json.optString("reply"))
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
                itemsIndexed(turns) { _, (role, text) -> Bubble(role, text, openLink) }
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
                placeholder = { Text("Ask about any client, policy, task…", fontSize = rsp(14)) },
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
