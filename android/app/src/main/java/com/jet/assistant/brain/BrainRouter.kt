package com.jet.assistant.brain

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * API keys, entered by the user in-app. NEVER hardcode keys, never sync them.
 * TODO(Brick 6 hardening): move from plain SharedPreferences to
 * EncryptedSharedPreferences / Android Keystore before daily use.
 */
data class JetKeys(
    val groq: String = "",
    val gemini: String = "",
    val openRouter: String = "",
) {
    companion object {
        fun load(context: Context): JetKeys {
            val prefs = context.getSharedPreferences("jet_keys", Context.MODE_PRIVATE)
            return JetKeys(
                groq = prefs.getString("groq", "") ?: "",
                gemini = prefs.getString("gemini", "") ?: "",
                openRouter = prefs.getString("openrouter", "") ?: "",
            )
        }
    }
}

data class BrainReply(val text: String, val provider: String, val personal: Boolean)

/**
 * Same routing + privacy rules as the laptop brain (core/brain.py):
 * Groq (gpt-oss-20b -> 120b, NEVER qwen) -> Gemini (NON-PERSONAL only)
 * -> OpenRouter :free (non-personal unless unlocked) -> offline rules.
 * One JET, three modes: JARVIS default ("sir"), FRIDAY dry wit in casual
 * chat, EDITH terse verification for errors/confirmations (no jokes there).
 */
class BrainRouter(private val keys: JetKeys) {

    private val systemPrompt = """
        You are JET, one assistant with three modes: JARVIS (formal butler,
        address the user as "sir"), FRIDAY (dry situational wit in casual
        chat), EDITH (terse verifier for errors and confirmations; never joke
        there). Answer directly with fetched facts, never deflect to a page,
        never invent numbers. Keep spoken replies concise, no markdown.
    """.trimIndent()

    private val personalHints = listOf(
        "my ", "remind me", "my reminder", "my note", "my fact", "i told you",
        "my file", "my phone", "my laptop", "home", "family", "password",
    )

    fun isPersonal(prompt: String): Boolean {
        val p = prompt.lowercase(Locale.ROOT)
        return personalHints.any { p.contains(it) }
    }

    suspend fun ask(prompt: String): BrainReply {
        val personal = isPersonal(prompt)
        offlineRule(prompt)?.let { return BrainReply(it, "offline-rule", personal) }

        // 1) Groq — everyday 20b, then 120b overflow. Personal OK here.
        if (keys.groq.isNotBlank()) {
            for (model in listOf("openai/gpt-oss-20b", "openai/gpt-oss-120b")) {
                chat("https://api.groq.com/openai/v1/chat/completions", keys.groq, model, prompt)
                    ?.let { return BrainReply(it, "groq:$model", personal) }
            }
        }
        // 2) Gemini — privacy-locked: non-personal prompts only.
        if (!personal && keys.gemini.isNotBlank()) {
            for (model in listOf("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")) {
                chat(
                    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    keys.gemini, model, prompt,
                )?.let { return BrainReply(it, "gemini:$model", personal) }
            }
        }
        // 3) OpenRouter :free — also non-personal by default.
        if (!personal && keys.openRouter.isNotBlank()) {
            for (model in listOf(
                "google/gemma-4-26b-a4b-it:free",
                "nvidia/nemotron-3.5-lightning:free",
                "z-ai/glm-5.3:free",
            )) {
                chat("https://openrouter.ai/api/v1/chat/completions", keys.openRouter, model, prompt)
                    ?.let { return BrainReply(it, "openrouter:$model", personal) }
            }
        }
        // 4) Honest offline fallback — never pretend a cloud answer happened.
        return BrainReply(
            "I'm offline or out of provider quota, sir. Local rules still work; " +
                "cloud answers resume when a provider does.",
            "offline",
            personal,
        )
    }

    private fun offlineRule(prompt: String): String? {
        val p = prompt.lowercase(Locale.ROOT).trim()
        val time = SimpleDateFormat("h:mm a", Locale.getDefault()).format(Date())
        val date = SimpleDateFormat("EEEE, d MMMM yyyy", Locale.getDefault()).format(Date())
        return when {
            p.contains("what time") || p == "time" -> "It's $time, sir."
            p.contains("what date") || p.contains("what day") -> "Today is $date, sir."
            else -> null
        }
    }

    /** OpenAI-compatible chat call; null on any failure so routing falls through. */
    private suspend fun chat(url: String, apiKey: String, model: String, prompt: String): String? =
        withContext(Dispatchers.IO) {
            try {
                val body = JSONObject()
                    .put("model", model)
                    .put(
                        "messages",
                        JSONArray()
                            .put(JSONObject().put("role", "system").put("content", systemPrompt))
                            .put(JSONObject().put("role", "user").put("content", prompt)),
                    )
                    .put("max_tokens", 800)
                val conn = (URL(url).openConnection() as HttpURLConnection).apply {
                    requestMethod = "POST"
                    connectTimeout = 15_000
                    readTimeout = 30_000
                    setRequestProperty("Content-Type", "application/json")
                    setRequestProperty("Authorization", "Bearer $apiKey")
                    doOutput = true
                }
                conn.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
                if (conn.responseCode !in 200..299) return@withContext null
                val json = JSONObject(conn.inputStream.bufferedReader().readText())
                json.getJSONArray("choices").getJSONObject(0)
                    .getJSONObject("message").getString("content").trim()
                    .ifBlank { null }
            } catch (e: Exception) {
                null
            }
        }
}
