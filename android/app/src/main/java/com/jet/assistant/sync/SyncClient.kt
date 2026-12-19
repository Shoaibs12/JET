package com.jet.assistant.sync

import android.util.Base64
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import javax.crypto.Cipher
import javax.crypto.Mac
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.PBEKeySpec
import javax.crypto.spec.SecretKeySpec

/**
 * Android side of BRICK 6 sync — mirrors core/sync.py exactly:
 * - Disabled cleanly unless Supabase URL + anon key + passphrase are set.
 * - Payloads are AES-256-GCM ciphertext envelopes (PBKDF2-HMAC-SHA256 key
 *   from the passphrase, AAD "jet-sync-v1:<collection>:<record_id>").
 * - Only facts/reminders/routines/settings/summaries/commands sync; raw
 *   audio, voiceprints, files/paths and API keys NEVER leave the device.
 * - Cross-device commands are HMAC-SHA256 signed; verify before executing.
 *
 * Skeleton status: pull + decrypt + command verify are implemented against
 * the documented envelope format; push/queue/apply-to-local-DB are stubs
 * for the next pass. Not compiled yet (no Android SDK in the workspace).
 */
class SyncClient(
    private val supabaseUrl: String = "",
    private val supabaseKey: String = "",
    private val passphrase: String = "",
    val deviceId: String = "android-jet",
) {
    val enabled: Boolean
        get() = supabaseUrl.isNotBlank() && supabaseKey.isNotBlank() && passphrase.isNotBlank()

    fun status(): Map<String, Any> = mapOf(
        "enabled" to enabled,
        "configured" to mapOf(
            "supabase_url" to supabaseUrl.isNotBlank(),
            "supabase_key" to supabaseKey.isNotBlank(),
            "sync_passphrase" to passphrase.isNotBlank(),
        ),
        "device_id" to deviceId,
        "collections" to ALLOWED_COLLECTIONS,
    )

    /** Fetch encrypted rows newer than [sinceEpochSec]; empty if disabled. */
    fun pullRows(sinceEpochSec: Double = 0.0): List<JSONObject> {
        if (!enabled) return emptyList()
        val query = "select=*&updated_at=" +
            URLEncoder.encode("gt.$sinceEpochSec", "UTF-8") + "&order=updated_at.asc"
        val conn = (URL("$supabaseUrl/rest/v1/jet_sync_records?$query")
            .openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 15_000
            readTimeout = 30_000
            setRequestProperty("apikey", supabaseKey)
            setRequestProperty("Authorization", "Bearer $supabaseKey")
        }
        if (conn.responseCode !in 200..299) return emptyList()
        val array = org.json.JSONArray(conn.inputStream.bufferedReader().readText())
        return (0 until array.length()).map { array.getJSONObject(it) }
            .filter { it.optString("collection") in ALLOWED_COLLECTIONS }
    }

    /** Decrypt one envelope; throws on wrong passphrase / tampering. */
    fun decryptPayload(collection: String, recordId: String, envelope: JSONObject): JSONObject {
        require(enabled) { "sync disabled: missing Supabase URL/key/passphrase" }
        require(envelope.optString("alg") == "AES-256-GCM" && envelope.optInt("v") == 1) {
            "unsupported envelope"
        }
        val salt = Base64.decode(envelope.getString("salt"), Base64.DEFAULT)
        val nonce = Base64.decode(envelope.getString("nonce"), Base64.DEFAULT)
        val ciphertext = Base64.decode(envelope.getString("ciphertext"), Base64.DEFAULT)
        val spec = PBEKeySpec(
            passphrase.toCharArray(), salt,
            envelope.optInt("iterations", 200_000), 256,
        )
        val keyBytes = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256")
            .generateSecret(spec).encoded
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(
            Cipher.DECRYPT_MODE,
            SecretKeySpec(keyBytes, "AES"),
            GCMParameterSpec(128, nonce),
        )
        cipher.updateAAD("jet-sync-v1:$collection:$recordId".toByteArray(Charsets.UTF_8))
        return JSONObject(String(cipher.doFinal(ciphertext), Charsets.UTF_8))
    }

    /**
     * Verify a signed cross-device command (signature, expiry, target,
     * replay nonce). Returns (ok, reason); never execute when !ok.
     * Canonical JSON must match core/sync.py: sorted keys, no spaces.
     * TODO: replace the naive canonicaliser with a sorted-key writer that
     * handles nested args identically to Python's json.dumps(sort_keys=True).
     */
    fun verifyCommand(
        command: JSONObject,
        seenNonces: MutableSet<String>? = null,
        nowEpochSec: Double = System.currentTimeMillis() / 1000.0,
    ): Pair<Boolean, String> {
        if (passphrase.isBlank()) return false to "SYNC_PASSPHRASE not configured"
        val signature = command.optString("signature")
        val unsigned = JSONObject(command.toString()).apply { remove("signature") }
        val expected = hmacHex(commandKey(), canonicalJson(unsigned))
        if (signature.isEmpty() || !constantTimeEquals(signature, expected)) {
            return false to "bad signature"
        }
        if (nowEpochSec > command.optDouble("expires_at", 0.0)) return false to "command expired"
        val target = command.optString("target_device")
        if (target.isNotEmpty() && target != deviceId) {
            return false to "command targets $target, not $deviceId"
        }
        if (seenNonces != null) {
            val nonce = command.optString("nonce")
            if (nonce.isEmpty() || nonce in seenNonces) return false to "replayed or missing nonce"
            seenNonces.add(nonce)
        }
        return true to "ok"
    }

    // TODO(next pass): pushRecords (encrypt + upsert), offline queue in
    // app-private storage, LWW apply into local SQLite. Envelope format and
    // denylist are already fixed by core/sync.py — do not diverge.

    private fun commandKey(): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(passphrase.toByteArray(Charsets.UTF_8), "HmacSHA256"))
        return mac.doFinal("jet-sync-command-signing-v1".toByteArray(Charsets.UTF_8))
    }

    private fun hmacHex(key: ByteArray, data: String): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key, "HmacSHA256"))
        return mac.doFinal(data.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
    }

    private fun constantTimeEquals(a: String, b: String): Boolean {
        if (a.length != b.length) return false
        var diff = 0
        for (i in a.indices) diff = diff or (a[i].code xor b[i].code)
        return diff == 0
    }

    private fun canonicalJson(obj: JSONObject): String {
        val keys = obj.keys().asSequence().sorted().toList()
        return keys.joinToString(",", "{", "}") { key ->
            JSONObject.quote(key) + ":" + canonicalValue(obj.get(key))
        }
    }

    private fun canonicalValue(value: Any): String = when (value) {
        is JSONObject -> canonicalJson(value)
        is org.json.JSONArray -> (0 until value.length())
            .joinToString(",", "[", "]") { canonicalValue(value.get(it)) }
        is String -> JSONObject.quote(value)
        else -> value.toString()
    }

    companion object {
        val ALLOWED_COLLECTIONS = listOf(
            "facts", "reminders", "routines", "settings", "summaries", "commands",
        )
    }
}
