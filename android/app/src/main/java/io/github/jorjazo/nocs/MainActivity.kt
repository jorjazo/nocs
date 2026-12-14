package io.github.jorjazo.nocs

import android.annotation.SuppressLint
import android.content.Intent
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.isVisible
import com.google.android.material.appbar.MaterialToolbar
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import java.util.concurrent.Executors

/**
 * The boxes: those found on the network now, and those opened before. The app opens
 * the last box at once; this list is where it goes back to choose another.
 */
class MainActivity : AppCompatActivity() {
    companion object {
        const val EXTRA_CHOOSE = "choose"
        private const val LOOKING_HINT_AFTER = 8_000L
    }

    private lateinit var store: BoxStore
    private lateinit var discovery: Discovery
    private val checks = Executors.newSingleThreadExecutor()
    private var found: List<Box> = emptyList()
    private val hint = Runnable { showLooking() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = BoxStore(this)
        val last = store.last
        if (savedInstanceState == null && !intent.getBooleanExtra(EXTRA_CHOOSE, false) && last != null) {
            BoxActivity.open(this, last)
            finish()
            return
        }
        setContentView(R.layout.activity_main)
        ViewCompat.setOnApplyWindowInsetsListener(findViewById(R.id.root)) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        val toolbar = findViewById<MaterialToolbar>(R.id.toolbar)
        toolbar.inflateMenu(R.menu.main)
        toolbar.setOnMenuItemClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
            true
        }
        findViewById<View>(R.id.add).setOnClickListener { askAddress() }
        discovery = Discovery(this) { boxes ->
            found = boxes
            render()
        }
    }

    override fun onStart() {
        super.onStart()
        if (!::discovery.isInitialized) return
        LocalNetwork.use(null)
        found = emptyList()
        render()
        discovery.start()
        window.decorView.postDelayed(hint, LOOKING_HINT_AFTER)
    }

    override fun onStop() {
        if (::discovery.isInitialized) {
            discovery.stop()
            window.decorView.removeCallbacks(hint)
        }
        super.onStop()
    }

    private fun open(box: Box) {
        store.remember(box)
        BoxActivity.open(this, box)
    }

    private fun render() {
        val foundList = findViewById<LinearLayout>(R.id.found)
        val knownList = findViewById<LinearLayout>(R.id.known)
        foundList.removeAllViews()
        knownList.removeAllViews()
        found.forEach { box -> foundList.addView(row(foundList, box, box.url, null)) }
        val known = store.all().filter { k -> found.none { it.url == k.url } }
        known.forEach { box ->
            knownList.addView(row(knownList, box, "${box.url} · ${getString(R.string.box_not_seen)}", box))
        }
        findViewById<View>(R.id.known_title).isVisible = known.isNotEmpty()
        findViewById<View>(R.id.looking).isVisible = found.isEmpty()
        findViewById<View>(R.id.spinner).isVisible = true
        findViewById<TextView>(R.id.looking_text).setText(R.string.boxes_looking)
    }

    private fun showLooking() {
        if (found.isNotEmpty()) return
        findViewById<View>(R.id.spinner).isVisible = false
        findViewById<TextView>(R.id.looking_text).setText(R.string.boxes_none_found)
    }

    private fun row(parent: LinearLayout, box: Box, detail: String, forgettable: Box?): View {
        val view = LayoutInflater.from(this).inflate(R.layout.item_box, parent, false)
        view.findViewById<TextView>(R.id.name).text = box.name
        view.findViewById<TextView>(R.id.detail).text = detail
        view.setOnClickListener { open(box) }
        if (forgettable != null) {
            view.setOnLongClickListener {
                MaterialAlertDialogBuilder(this)
                    .setTitle(getString(R.string.box_forget, box.name))
                    .setPositiveButton(R.string.box_forget_confirm) { _, _ ->
                        store.forget(box.url)
                        render()
                    }
                    .setNegativeButton(R.string.cancel, null)
                    .show()
                true
            }
        }
        return view
    }

    private fun askAddress() {
        @SuppressLint("InflateParams") // a dialog's view has no parent yet
        val content = LayoutInflater.from(this).inflate(R.layout.dialog_address, null, false)
        val layout = content.findViewById<TextInputLayout>(R.id.address_layout)
        val field = content.findViewById<TextInputEditText>(R.id.address)
        val dialog = MaterialAlertDialogBuilder(this)
            .setTitle(R.string.box_add_title)
            .setView(content)
            .setPositiveButton(R.string.add, null)
            .setNegativeButton(R.string.cancel, null)
            .create()
        fun submit() {
            val url = Address.normalize(field.text?.toString() ?: "")
            if (url == null) {
                layout.error = getString(R.string.box_add_invalid)
                return
            }
            layout.error = null
            layout.helperText = getString(R.string.box_add_checking)
            LocalNetwork.use(url)
            checks.execute {
                val health = Health.fetch(url)
                runOnUiThread {
                    if (isFinishing || !dialog.isShowing) return@runOnUiThread
                    layout.helperText = null
                    if (health == null) {
                        layout.error = getString(R.string.box_add_failed, url)
                    } else {
                        dialog.dismiss()
                        open(Box(url, health.name))
                    }
                }
            }
        }
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener { submit() }
        }
        field.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_GO) submit()
            true
        }
        dialog.show()
    }
}
