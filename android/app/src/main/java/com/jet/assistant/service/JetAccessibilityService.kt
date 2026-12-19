package com.jet.assistant.service

import android.accessibilityservice.AccessibilityService
import android.os.Bundle
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo

/**
 * Screen read / tap / type via AccessibilityService.
 *
 * Safety contract (mirrors the laptop's confirm_required tools):
 * - Reading screen text is allowed once the user enabled the service.
 * - Tap/type NEVER run silently: [confirmAction] must be wired by the UI
 *   and return true for that exact action, otherwise the action is refused.
 *   Default confirmer denies everything.
 * - Password fields are never read back.
 */
class JetAccessibilityService : AccessibilityService() {

    override fun onServiceConnected() {
        instance = this
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Skeleton: no passive harvesting. Screen content is read only when
        // a command explicitly asks via readScreenText().
    }

    override fun onInterrupt() { }

    override fun onDestroy() {
        if (instance === this) instance = null
        super.onDestroy()
    }

    /** Visible text on the current screen, capped; password fields excluded. */
    fun readScreenText(maxNodes: Int = 200): List<String> {
        val root = rootInActiveWindow ?: return emptyList()
        val out = mutableListOf<String>()
        val stack = ArrayDeque<AccessibilityNodeInfo>()
        stack.add(root)
        while (stack.isNotEmpty() && out.size < maxNodes) {
            val node = stack.removeLast()
            if (!node.isPassword) {
                node.text?.toString()?.takeIf { it.isNotBlank() }?.let { out += it }
                node.contentDescription?.toString()
                    ?.takeIf { it.isNotBlank() }?.let { out += it }
            }
            for (i in 0 until node.childCount) {
                node.getChild(i)?.let { stack.add(it) }
            }
        }
        return out
    }

    /** Tap the first clickable node whose text/description contains [label]. */
    fun tapByText(label: String): Boolean {
        if (!confirm("Tap \"$label\"")) return false
        val root = rootInActiveWindow ?: return false
        val node = findNode(root) { candidate ->
            val text = candidate.text?.toString() ?: ""
            val desc = candidate.contentDescription?.toString() ?: ""
            text.contains(label, ignoreCase = true) ||
                desc.contains(label, ignoreCase = true)
        } ?: return false
        var current: AccessibilityNodeInfo? = node
        while (current != null && !current.isClickable) current = current.parent
        return current?.performAction(AccessibilityNodeInfo.ACTION_CLICK) ?: false
    }

    /** Type into the focused editable field (never a password field). */
    fun typeText(text: String): Boolean {
        if (!confirm("Type \"$text\"")) return false
        val root = rootInActiveWindow ?: return false
        val focused = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) ?: return false
        if (focused.isPassword || !focused.isEditable) return false
        val args = Bundle().apply {
            putCharSequence(
                AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text,
            )
        }
        return focused.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
    }

    private fun confirm(description: String): Boolean =
        confirmAction?.invoke(description) ?: false

    private fun findNode(
        root: AccessibilityNodeInfo,
        match: (AccessibilityNodeInfo) -> Boolean,
    ): AccessibilityNodeInfo? {
        val stack = ArrayDeque<AccessibilityNodeInfo>()
        stack.add(root)
        var visited = 0
        while (stack.isNotEmpty() && visited < 500) {
            val node = stack.removeLast()
            visited++
            if (match(node)) return node
            for (i in 0 until node.childCount) {
                node.getChild(i)?.let { stack.add(it) }
            }
        }
        return null
    }

    companion object {
        @Volatile var instance: JetAccessibilityService? = null

        /**
         * UI-wired confirmation gate. Must show the exact action to the user
         * and return their decision. Null (default) = deny all tap/type.
         */
        @Volatile var confirmAction: ((String) -> Boolean)? = null
    }
}
