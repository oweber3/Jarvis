<div align="center">

# Jarvis

### Your intelligence. Your hardware.

A private, local-first voice assistant that lives on your computer.<br>
Talk naturally, as if Jarvis were a third person in the room.

**Voice-first · Local AI · Personal memory · No subscription required**

[**Download Jarvis →**](https://github.com/oweber3/jarvis/releases) &nbsp; · &nbsp; [Get started](#quick-install) &nbsp; · &nbsp; [Explore the app](#inside-jarvis) &nbsp; · &nbsp; [About this project](#about-this-project)

</div>

---

## An assistant that lives with you, not in the cloud

Jarvis is built to be part of the conversation, not another screen to type into. Talk through an idea, discuss plans with a friend, then ask “Jarvis, what do you think?” While listening, it keeps a short, temporary rolling transcript of nearby speech so it can join an ongoing conversation using what was just discussed, without you having to repeat the background.

Say “Jarvis” anywhere in a sentence and follow up naturally. Speech recognition, language models and speech synthesis run on hardware you control. The orb gives your voice assistant a presence on the desktop, glowing and moving with what Jarvis is doing; chat is there when you would rather type.

Your conversation memory stays on your computer by default. Sensitive information is redacted before it reaches model context or the saved diary. Web search, weather and connected tools use the network when you ask for those capabilities; local conversation does not require a cloud AI account.

<p align="center">
  <img src="docs/img/face.png" alt="Jarvis's orb, a blue light that floats directly on your desktop and moves with your voice" width="420">
</p>

<p align="center"><sub>A voice, a face, and a place in the conversation.</sub></p>

## Quick Install

**1. Download the app.** Choose your platform from [GitHub Releases](https://github.com/oweber3/jarvis/releases), or [run from source](#for-developers) if no release is published for your platform.

| Platform | Package | Open |
| :--- | :--- | :--- |
| macOS · Apple Silicon | `Jarvis-macOS-arm64.zip` | Extract, move to Applications, then right-click → Open |
| Windows · x64 | `Jarvis-Windows-x64.zip` | Extract, then run `Jarvis.exe` |
| Linux · x64 | `Jarvis-Linux-x64.tar.gz` | Extract, then run `./Jarvis/Jarvis` |

**2. Follow setup.** Jarvis opens it the first time you start. **Get started** asks only for what is missing: [Ollama](https://ollama.com/download) and its models, downloaded when you say so. **I'd rather choose every setting** also offers speech recognition and a model server of your own. Running setup again (tray menu, **Help → Setup Wizard**) keeps your settings and saved keys. Remove keys separately in Settings. The server can be Ollama or an OpenAI-compatible one you already run, such as LM Studio, oMLX or llama.cpp. The longer route also lets you allow the Claude and Codex reply modes; leave them off to stay fully offline.

**3. Make it yours.** Allow microphone access and let the first model downloads finish. When Jarvis reports that it is listening, try:

> “Jarvis, help me think through my day.”

Choose **Open Chat** from the tray menu when you would rather type. Text replies are silent.

Click the floating orb to wake Jarvis. Click again to deactivate him, or click during a reply to stop it. Drag to move it and scroll or pinch to resize. Right-click for Chat, size, colour, Always on Top and Hide. Use **Settings > General** for keyboard access to size, colour and Always on Top. **Show Jarvis** in the tray brings the orb back. Jarvis remembers your placement and whether you hid the orb.

Choose **Blue** (default), **Grey**, **Violet** or **Emerald** under **Settings > General > Orb colour** (`orb_colour`). The pointer ring and paired phone follow your choice. The orb respects reduced motion.

The orb pulses while Jarvis starts and brightens once when you can speak. On Windows, a quiet chime also lets you know when Jarvis is ready, even if you hide the orb. Turn it off under **Settings > General > Ready Sound**.

When you say his name, the orb lights up at once with a bloom of soft light, then keeps a gentle glow while he listens. It dims and pulses slowly while he thinks. If you have hidden the orb, it comes back for that conversation and hides again afterwards, except over a full-screen game or video.

<details>
<summary><strong>Hardware and model choices</strong></summary>

Memory needs depend on model size, quantisation, context length and speech recognition. Both Ollama and OpenAI-compatible setup show a memory budget; you can edit estimates for models served through an OpenAI-compatible endpoint. Smaller models trade capability for lower resource use.

| Starting point | Chat model |
| :--- | :--- |
| Smaller hardware | `qwen3.5:0.8b` |
| Default | `qwen3.5:9b` |
| Most reliable PC control (12 GB+ GPU) | `gemma4:12b` |
| Alternatives | `gemma4:e2b`, `gemma4:e4b` |
| Larger local setup | `qwen3.8:27b` |

Budget memory for Whisper and, when different from chat, the fast model used for voice intent and tool routing. Apple Silicon uses unified memory; other GPUs use dedicated VRAM.

Optionally, **Settings → Advanced → Tool Model** lets a separate model choose and call tools while the chat model writes the reply. Setting it to the same model as chat costs no extra memory and made Qwen 3.5 noticeably more reliable; a different model only helps if both fit in memory together, or every request reloads them.

**Quick reference for PC control.** 28 everyday requests (volume, media, settings, windows, files, websites, PDFs, weather, web search), each run three times through Jarvis in local mode on an RTX 5070 (12 GB). "Correct" means the right tool with the right arguments and a sensible reply. Speed is the median time from request to reply.

| Model (chat, fast and tool) | Download | Correct | Speed |
| :--- | :--- | :--- | :--- |
| `gemma4:12b` | 7.6 GB | 82/84 | 2.7 s |
| `gpt-oss:20b` | 13.8 GB | 74/84 | 5.9 s |
| `granite4.2:8b` | 5.3 GB | 70/84 | 1.5 s |
| `qwen3.5:9b` (fast model `qwen3.5:4b`) | 6.6 + 3.3 GB | 64/84 | 1.7 s |
| `qwen3.5:4b` | 3.3 GB | 63/84 | 1.4 s |

Pick the highest row that fits in your GPU memory next to Whisper. When a web search came back with nothing useful, most models invented race results in one or two of three tries; only the `qwen3.5:9b` setup never did. Smaller GPUs and CPU-only setups were not measured. Full results and method: [docs/TOOL_MODEL_BENCHMARK.md](docs/TOOL_MODEL_BENCHMARK.md).

</details>

## What you can do

- **A third person in the room.** Bring Jarvis into an ongoing conversation with friends, talk through a problem aloud, or ask it to weigh in on a decision. “Jarvis, what do you think?” draws on the recent discussion, not just that one sentence.
- **Remember beyond one session.** Search your local diary and knowledge graph. Jarvis groups new diary entries by the local day you spoke or typed. Browse what Jarvis has stored under **History > Memory** in the tray. If a save is in progress, the viewer may ask you to retry a deletion.
- **Lists and notes.** “Add milk and eggs to my shopping list”, “tick off the eggs”, “what's on my to-do list?”, “note that the wifi password is on the router”, “what notes did I take about the wifi?”. Any list name works. Kept in the local database; clearing or deleting a list and deleting a note are asked first.
- **Learns where your things are.** Say "open my lab report template"; if several files match, Jarvis asks which one, then remembers. You can also tell it: "my school stuff is in the Fall 2026 folder", "which files have I named?", "forget that name". It follows a file you move or rename on the same drive, and asks again if it is gone. Kept in the local database.
- **Run your Windows desktop by voice.** Apps, windows, files, settings, media and other apps' buttons, with routine actions done straight away and anything destructive asked first. See [Control your PC](#control-your-pc) for examples.
- **Timers, alarms and reminders.** "Set a 10 minute pasta timer", "remind me at 2:30 to call the dentist", "wake me at 7". Several timers at once, reminders that survive a restart, and anything missed while Jarvis was off is announced when it starts. All local. See [configuration](docs/CONFIGURATION.md#timers-alarms-and-reminders).
- **Pick its personality.** Butler (dry wit, the default), Plain (shortest useful answers, no wit), Friendly (warm and casual) or your own description, in Settings → Assistant or by saying "switch to plain mode", "be friendly" or "switch to butler mode". It applies in all reply modes, and safety, confirmations and honesty never change. See [configuration](docs/CONFIGURATION.md#personality).
- **Make it yours.** Chain steps into a routine, open a whole desk set-up as a workspace, or add tools through MCP. See [Routines, workspaces and your own tools](#routines-workspaces-and-your-own-tools).
- **Use a model API (optional).** [API mode](#api-mode-optional) sends accepted requests to your chosen provider for separately billed replies. The local assistant needs no API key.
- **Use your Claude or ChatGPT subscription (optional).** When you want a stronger model than your PC runs, Jarvis can hand requests to Claude Code or Codex, signed in with the subscription you already pay for, so there is no API key and no separate billing. Speech, safety checks and the desktop controls stay on your PC, and "go local" switches back at any time. See [Switching who answers](#switching-who-answers).
- **Look back at your day (opt-in).** Turn on the activity log and ask “what was I working on yesterday afternoon?”. Jarvis answers from a local record of which app was in front and its window title, and can name the files you opened then; see [Activity log](#activity-log-optional).
- **Ask about your own documents (opt-in).** Turn on document search and ask “what did my lease say about pets?” or “find my notes about the thermodynamics exam”. Jarvis searches a local index of the text, PDF and Word files in folders you choose and cites the file it answers from; see [Document search](#document-search-optional).
- **Your calendar and inbox, read only (opt-in).** Ask “what's on today?”, “when is my next meeting?”, “any new emails?” or “read me the latest email from Sam”. Add Gmail, any IMAP mailbox, a calendar link (Google, Outlook.com and most calendar apps offer one) or classic Outlook in Settings; Jarvis never sends, deletes or changes anything. See [Calendar and email](#calendar-and-email-optional).
- **Fast local commands.** Confident English commands such as “What time is it?”, “Open Word”, “Set volume to 30%” and “Pause the music” execute through the usual tools and safety checks without a model round trip. Voice skips the collection wait too. Uncertain requests keep the conversational path; app commands require a ready local catalogue. See [configuration](docs/CONFIGURATION.md#fast-local-commands) to disable fast routing.
- **Starts talking sooner.** At the PC, Jarvis can read the first sentences while the local model, Codex or Claude finishes writing. It masks secrets and waits when it cannot identify the answer. If you cut in, Jarvis remembers only what you heard. To wait for the complete answer every time, turn off **Settings → General → Speak Replies Early**.
- **Dictate into other apps.** Hold a hotkey, speak, then release to paste locally transcribed text. See the [platform limitations](#known-limitations) first.
- **Only your voice, and talk over Jarvis.** Optionally enrol your voice (`python scripts/enrol_voice.py`, a few prompted phrases) so Jarvis ignores games, videos and other people, and lowers its voice the moment you talk over it. The voiceprint stays on your PC beside `config.json`, never leaves it and can be deleted from Settings. Uses a small local model and needs no cloud. See [configuration](docs/CONFIGURATION.md#voice-recognition-and-talking-over-jarvis).
- **Reacts the moment you say its name.** A small local model hears "Jarvis" while you are still talking, so the orb lights up straight away. What you said still decides whether Jarvis answers. See [configuration](docs/CONFIGURATION.md#reacting-to-the-sound-of-the-wake-word).
- **Type when you need to.** The companion chat shares your voice conversation and memory. Text replies are silent, and you can rewind a sent message to regenerate from that point.

### Bring Jarvis into the discussion

> **You:** We could have a picnic tomorrow.
>
> **A friend:** Depends on the weather. Should we plan something indoors instead?
>
> **You:** Jarvis, what do you think?

Jarvis can use the recent conversation to understand that you are asking about the weather for the picnic, rather than treating the last sentence as an isolated question. This is the experience it is built around. How reliably it understands the context depends on speech recognition and your chosen model; see the [evaluation results](EVALS.md).

### Control your PC

On Windows, Jarvis's built-in tools understand requests like these. Simple English commands run instantly without a model; everything else goes through the model you chose.

| Area | Try saying |
| :--- | :--- |
| Apps and windows | "Open Word", "put Apple Music on my second monitor", "move this to the left", "maximise it", "close this", "switch to the next desktop" |
| Chrome tabs | "Close every tab that isn't about my calculus homework", "close the YouTube tabs", "how many tabs do I have open?" (Jarvis reads the closing list back before it closes more than one tab; Edge tabs are not supported) |
| Files and folders | "Open my report", "find the PDF I downloaded yesterday", "what are the biggest files in Downloads?", "move it to Documents" |
| Settings and system | "Set volume to 30%", "pause the music", "turn the brightness down", "open Bluetooth settings", "what's using the most RAM?" |
| Other apps | "Click Save in this dialog", "in Notepad, open the Format menu", "go to page 42" or "jump to the methods chapter" in an open PDF |
| Your screen | "What's on my screen?", "what does this error mean?" |
| Selected text | Highlight a passage and say "make this shorter", "fix the grammar", "make it more formal" or "translate this to Spanish". Review the edit before replacing anything. |
| Sums and conversions | "What's 15% of 80?", "what is 17 times 23?", "convert 72 Fahrenheit to Celsius", "how many cups in a litre?" (worked out exactly on your PC, not guessed by the model; currency is not supported offline) |
| Long-term memory | "Which telescope did I tell you I bought last winter?" Local recall works offline. Cloud modes can use `memorySearch` only with your permission. |
| Everything else | Web search, weather, time, nutrition tracking and optional location awareness |

- **Follow-ups just work.** "Close this" acts on the window in front of you, and after Jarvis opens or moves something, "move it" or "close it" act on that exact window.
- **Asks before anything risky.** Deleting, overwriting, shutting down, opening an app's uninstaller or clicking a control that sends, deletes or buys needs your confirmation. Password fields are never touched, files are only moved, copied or renamed inside your home folder, and nothing is ever overwritten silently. Jarvis cannot delete files at all until you turn on **Allow File Deletion** in Settings → Computer control.
- **Sees your screen only when you ask.** The screenshot is read offline and never stored, and one switch in Settings removes the ability entirely.
- **Edit selected text by voice.** Local Ollama rewrites the highlighted text privately. Check both versions, then say “yes” to accept or “no” to cancel. You can also choose **Try again** or **Copy**. Under **Settings → Privacy**, **Edit selected text** is off by default for Codex, Claude and Custom API. Each switch lets that provider request a local preview. The edit tool sends neither version to the provider. [How editing works](docs/CONFIGURATION.md#edit-selected-text)
- **Autopilot.** Turn on **Allow Autopilot** in Settings → Computer control. Changes save automatically. Check **Model Used**, click **Restart Jarvis** when prompted and wait for **Listening**. Say "start autopilot" for step-by-step guidance, or "take control" to let Jarvis click, type and open apps. If several buttons say Edit, try asking for "the Edit button on the right". While the frame is visible you can speak without the wake word. With fast commands on, "Click Apply" can use one exact Windows match. In "Move Chrome left and also move Notepad right", the first move can start while you speak. So can the first site in "Open YouTube on the left and Google Docs on the right". A correction can stop the next move. Clicks, typing and approvals wait for the full sentence. Control pauses for your mouse or keyboard and checks the result. It can switch windows, arrange them side by side, select browser tabs and open apps and sites without asking. It asks before sending, paying, deleting or launching a program file, unless you turn off **Ask Before Risky Steps**. After a spoken question, answer yes or no without the wake word. Anyone nearby can answer when speaker verification is off. Each approval covers one action. Real input and sharing your screen with a cloud model each require separate permission. [How to use Autopilot](docs/CONFIGURATION.md#autopilot)
- **Gesture snapping.** Turn on **Allow Gesture Control** in Settings → Computer control, then say "start gesture control": your webcam counts your raised fingers, so you raise one finger to aim, make a fist to grab the window under the pointer and move it, then raise a finger or open your hand to snap the window into one of your PowerToys FancyZones zones on any monitor. Raise two fingers and hold your hand higher or lower to scroll. Open your hand flat to pause, or hold it up for a second to make Jarvis listen. Say "click", "double click" or "right click" to click where you point, pull two open hands apart or together to zoom, and cross your wrists or say "stop gesture control" to turn the camera off. A glowing ring round the pointer shows where it is while gesture control is on. Tracking runs on this PC: no camera image or hand position is kept, logged or sent to a cloud model, and the camera can only be turned on at the PC, not from the phone. [More →](docs/CONFIGURATION.md#gesture-snapping)
- **Apple Music.** Turn on **Allow Apple Music** in Settings → Connections, then say "play Bohemian Rhapsody", "put on some Taylor Swift" or "play my Road Trip playlist": Jarvis opens it in the Apple Music app and starts it. Off by default, because finding a song, album or artist sends the words you asked for to Apple's public search; your own playlists are found in the app and nothing is sent. [More →](docs/CONFIGURATION.md#apple-music)
- **Smart home.** Turn on **Control My Smart Home** in Settings → Connections → Smart home and connect your own Home Assistant (or an MQTT broker for ESPHome, Tasmota, WLED and Zigbee2MQTT devices), then say "turn off the kitchen lights", "dim the bedroom lamp", "is the garage door open?" or "set the thermostat to 21". Govee, Feit, Hue, Kasa, Matter and anything else Home Assistant supports works the same way. Jarvis uses only the devices you expose to voice assistants, talks only to your hub on your home network, and always asks before it unlocks a door, disarms an alarm, opens a garage door or gate, runs a script or changes more than 10 devices. Off by default. [Setup guide →](docs/SMART_HOME_SETUP.md)
- **Roku TV.** A Roku TV on your home network ("turn off the TV", "put on Netflix", "search for Dune on the TV", or "play this on the TV" with a copied YouTube or Netflix link) is built in ([setup](docs/CONFIGURATION.md#roku-tv)).

### Routines, workspaces and your own tools

- **Routines** chain anything Jarvis can do under one name. Do the steps once, say "save that as movie mode" and confirm the read-back. From then on "start movie mode" runs them all, asking first only when a step needs confirmation. A routine can also run on its own at a time of day ("run my morning briefing every weekday at 7"), and a briefing routine reads out what its steps found, such as the weather and the news. [More on routines →](docs/CONFIGURATION.md#routines)
- **Workspaces** open a whole desk set-up at once. "Open my study workspace" opens the documents, sites and apps you listed, each on the monitor and zone you chose, including your PowerToys FancyZones layouts. [Set one up →](docs/CONFIGURATION.md#workspaces)
- **Your own tools** come from MCP servers: browser automation, smart-home control, GitHub, databases and more. Jarvis picks the relevant tools for each request. [Integration examples →](docs/CONFIGURATION.md#mcp-integrations)
- **Your own code** can live in `extensions/` as a local extension: tools, fast commands, a Settings page or an extra voice output for your own hardware, loaded only when you name it and untouched by Jarvis updates. [How extensions work →](extensions/README.md)

## Inside Jarvis

The supporting desktop interfaces keep setup, activity and settings within reach. The screenshots below use current widgets with demo data, each on its own row so you can read the interface without opening an image viewer.

### A guided start

Setup is a short meeting with Jarvis. He asks one question at a time, out loud if you like (there is a mute button on every page), and his orb listens and thinks as you go. **Get started** sorts out only what your computer still needs, then gets to know you. Every personal step can be skipped, and you never have to edit a configuration file:

- **Your name**, and anything else Jarvis should know
- **How Jarvis talks**: a personality and a voice, with a sample
- **Your memories**: paste what another assistant knows about you and choose what to keep
- **What else you use**: Apple Music, and where to set up calendar, email and smart home
- **Your microphone**: say something and watch Jarvis hear you

If you would rather choose the runtime yourself, pick **I'd rather choose every setting**.

<p align="center">
  <img src="docs/img/setup-provider.png" alt="Current setup wizard with separate cards for Ollama and an OpenAI-compatible local server" width="900">
</p>

### Progress you can actually follow

The activity timeline keeps ordinary events readable. Downloads have a separate card with transferred bytes, percentage, speed and remaining time when the downloader provides them. Loading and warmup are distinct stages.

<p align="center">
  <img src="docs/img/logs.png" alt="Jarvis Logs showing a speech model download at 48 percent, transferred bytes, speed, remaining time and a yellow optional-location warning" width="900">
</p>

### Your setup, without the JSON

Open **Settings…** from the tray and search by name or description. General and Chat settings share one choice for all desktop windows, Light, Dark or Match system. Assistant lets you set up a provider before you choose **Use**. Privacy shows exactly what each provider may see.

Edits save automatically. Finish typing to save a text field. An invalid entry leaves the saved value intact. A single restart button appears when a change needs one.

<p align="center">
  <img src="docs/img/settings-window.png" alt="General settings with search, appearance and orb controls" width="900">
</p>

### A voice you choose

Pick how Jarvis sounds in **Settings → Voice**, then press **Preview** to hear it. Every voice runs on your PC; there is no cloud voice, not even as an option.

- **Piper** (default) is the lightest and fastest on any PC, with 37 English voices to choose from.
- **Kokoro** sounds more natural. It needs about 350 MB of voice files (downloaded once, the first time you preview or use it) and more memory, and on a PC without a graphics card it starts speaking a little later. Until its files are ready, or if it cannot load, Piper speaks instead and the log says why.
- **Chatterbox** clones a voice from a short recording (only your own voice, or someone's who has agreed to it).

Voice files come from fixed addresses and are checked before use; after that they work offline.

### A quiet companion to voice

When speaking is inconvenient, choose **Open Chat** from the tray. It picks up the same conversation and memory, without reading text replies aloud. Away from the desk, [phone access](#phone-access-optional) brings the same conversation, and a full-screen voice mode with the orb, to your phone's browser. Use [chat](#web-chat) to organise conversations into projects and choose a model.

<p align="center">
  <img src="docs/img/chat-window.png" alt="Jarvis chat with projects, a new message box and local model controls" width="900">
</p>

## Known limitations

This fork is developed and tested on Windows 11, and the desktop controls are Windows only. macOS and Linux keep the upstream voice, chat and memory features but are tested less. Model choice and hardware affect response quality and speed; [automated evaluation results](EVALS.md) show what is being measured.

- **Editing selected text depends on the editor.** Keep the selection still until the preview opens. Edits are plain text. Some apps support only Copy or expose no selection. A temporary clipboard copy can enter Windows clipboard history. [Limits and privacy](docs/CONFIGURATION.md#edit-selected-text)
- **macOS 26+ dictation is unavailable** because of a pynput incompatibility. This limitation concerns the global dictation hotkey.
- **Stopping Jarvis by voice can lag over loud playback.** While Jarvis is working, say “Jarvis, stop” to cancel the request. An action already under way can still finish. During speech, a plain “Stop” or “Jarvis, stop” stops it (say “Jarvis, stop” if Jarvis is saying the word “stop” at that moment). When the microphone hears Jarvis's own voice loudly, the stop can wait for a few seconds of audio, and a stop that Whisper merges with several of Jarvis's words, or phrased differently (“please stop”), depends on the intent judge. Headphones or a lower speaker volume help.
- **No mobile app store app.** Phone access is a web page your PC serves to your phone's browser. Voice from the phone needs HTTPS (`python -m jarvis.remote cert --local` on your home network, or `python -m jarvis.remote cert` with Tailscale), the PC must be on, and the phone needs your home network or your own VPN. Voice is not available while you speak or Jarvis is busy at the PC.
- **Chat needs Jarvis running.** Finish setup and start listening from the tray. Chat reconnects when listening restarts. Replies arrive as complete messages.
- **Check an Autopilot session.** Under **Settings → Computer control → Autopilot**, choose **Open folder** to see why Jarvis asked or stopped. [Local logs](docs/CONFIGURATION.md#autopilot-logs) can include requests, window titles and replies. They are on by default in development builds and off in stable releases. **Delete logs** removes them after confirmation.
- **Supervise Autopilot.** Small local models can struggle with Control. In apps with few accessible controls, Jarvis can use local OCR or a picture if Screen Awareness is on. It can still miss icons or misread an outcome. Watch the frame and press Esc twice or click Stop to end the session. [Test results and limits](docs/AUTOPILOT_ROADMAP.md)
- **Gesture snapping is new and tuned on one webcam.** Telling a fist from an open or pointing hand is checked against thousands of people's hands from a public dataset (HaGRID), but grab and release timings are replayed from those photos, not yet tried on many webcams. Finger up and down thresholds, scroll speed and smoothing are adjustable in Settings → Computer control → Gesture control, and `python -m jarvis.gestures --preview` shows what the camera sees. Windows does not let it move, scroll, zoom or click apps running as administrator, crossed wrists and the two-hand zoom are tuned on synthetic hands until tried on more webcams, and it snaps only into FancyZones zones (without PowerToys a window stays where you drop it).
- **First-run downloads can take time.** Whisper and language models can be large. Check Logs for progress before assuming startup is stuck.
- **Whisper Turbo can pick up another speaker.** Even with word hints, overlapping voices can lead to the wrong command. Try it with your usual microphone before relying on it. The default remains `medium`.
- **Codex and Claude modes are cloud inference.** They are opt-in, send requests to OpenAI or Anthropic using your own Codex or Claude sign-in, take a few seconds per request, and stop with a clear message if a Codex or Claude Code update changes the interface they use (Codex's is marked experimental).
- **Follow-ups that don't name their target depend on the reply model.** "Close this" or "move this to my other monitor" act on the window you're looking at (never Jarvis's own windows); after Jarvis opens, focuses or places a window, "move it to the second monitor", "maximise it" or "close it" act on that exact window; after it uses the TV or the media player, "turn it off" or "pause it" go there. Codex mode handles these reliably; Claude mode receives the same records. Small local chat models (around 4B and below) usually fail to act on them, and mid-size local models sometimes report an action they did not take, so check the result when using local mode. "Make this louder" changes the PC's master volume (there is no per-app volume).
- **Controlling other apps depends on what they expose.** UI Automation works with controls an app publishes to Windows accessibility. Jarvis never moves the mouse or types keys for you, so a control without an accessible action, or one that needs keyboard focus, is reported as something to do by hand. Win32 list and combo boxes change their selection without notifying some apps. Small local models (such as `qwen3.5:0.8b`) are unreliable at app control, and mid-size local models sometimes describe a click instead of making it, so check the app when using local mode.
- **PDF page jumps use the viewer's page box.** PDFgear and Chrome move to the page directly. When there is no usable page box (Edge needs Enter to confirm one), Jarvis opens the file at that page instead, in Chrome when Chrome was showing it and otherwise in Edge, and says so.
- **Document search reads text, not pictures.** Scanned PDFs without a text layer, images, `.doc`, `.odt` and spreadsheets are not searchable, and the first index of a large folder takes a while (it runs in the background while Jarvis is idle). OneDrive files kept online-only are skipped rather than downloaded.
- **Apple Music playback follows the app's own layout.** Jarvis presses the app's Play controls through Windows accessibility, so an Apple Music update that changes them can stop it working until Jarvis is updated; it then says it could not find the Play control rather than pressing anything else. Songs you uploaded yourself and Apple's editorial playlists cannot be searched.
- **The activity log is Windows only and records what is in front, not what you did there.** It sees the application and window title, and Windows' list of recently opened files, so it can say you opened a spreadsheet called budget, not which cells you edited.
- **Gmail needs an app password, and the new Outlook cannot be read.** Google's sign-in is used for Google Calendar only (reading Gmail through it would need a paid security audit), so Gmail is added with an app password. The new Outlook app has no interface Jarvis can use, and Outlook.com mail refuses passwords, so Outlook.com mail can only be read through classic Outlook. Its calendar works through a calendar link.
- **With the Chatterbox voice, the orb does not follow Jarvis's own voice.** Only the Piper and Kokoro voices report how loud each moment of a reply is; with Chatterbox the orb follows what the microphone hears instead.
- **Kokoro is slower to start on the processor.** On a PC without a usable graphics card it begins speaking about 0.3 to 1 second after a reply is ready (Piper takes about 0.1 to 0.3 seconds) and uses roughly 600 MB of memory. Using an NVIDIA graphics card (**Runs On** in Settings) needs the graphics card build of ONNX Runtime, which the standard install does not include. Instead, run `python -m jarvis.output.kokoro_gpu install` (about 1.9 GB, from source installs only): it sets up a separate graphics card helper that leaves Jarvis's own libraries alone, and Kokoro then starts speaking in about 0.2 seconds. The voices offered are English only.
- **Optional capabilities need their dependencies.** Location awareness needs a GeoLite2 database. Semantic memory search needs working embeddings; otherwise search falls back to keywords.

## Configuration

Most people can use **Settings…** from the tray. Advanced setups can edit `~/.config/jarvis/config.json`. API keys stay in Windows Credential Manager or macOS Keychain. Settings shows only whether one is stored. MCP server definitions are separate. Their arguments and environment values are masked in the editor but stored in plain text in `config.json`.

Save the file as UTF-8, with or without a byte order mark. If Jarvis cannot read it as a JSON object, it leaves the file untouched. Correct the file before trying to save again. A malformed number uses the default at runtime and the warning names the setting.

[**Open the configuration guide →**](docs/CONFIGURATION.md)

[Automatic speech detection](docs/CONFIGURATION.md#speech-detection) uses the included Silero model offline to hear when you finish speaking in noise. Jarvis shows what a slow reply is waiting for and speaks a short update during a longer wait. See [PC voice timings](docs/VOICE_LATENCY.md) to measure a request without using your microphone.

Ollama inference uses a stable context window (`llm_num_ctx`, default 8192) and keeps models loaded for `llm_keep_alive` after each request (default 30 minutes, 1 minute in Low Power Mode). Routing (8 s) and chat (45 s) have separate timeout settings from tool execution (300 s); explicit overrides are honoured.

The guide covers local model servers, speech recognition, Low Power Mode, voices, dictation, location, MCP integrations, [monitor and zone placement](docs/CONFIGURATION.md#monitor-and-zone-placement) and troubleshooting.

### Dictation at a glance

If history is damaged, Jarvis keeps a local copy beside the history file before saving new entries. These `dictation_history.json.*.bak` files can contain private text. Clearing history leaves recovery copies in place.

| Platform | Default hotkey |
| :--- | :--- |
| Windows | Ctrl + Win |
| macOS, where supported | Ctrl + Option |
| Linux | Ctrl + Alt |

Hold to record and release to paste. Double-tap for hands-free recording. Optional filler-word removal, a custom dictionary and dictation history are available in Settings. macOS needs Accessibility permission; Linux requires X11, with limited Wayland support.

### Bring your own tools

Connect MCP servers for browser automation, Home Assistant, GitHub, databases and more. Credentials and network access depend on the tools you choose. Review a server's permissions before enabling it. Most catalogue servers run on Node.js, which Jarvis does not bundle: when you tick one in setup and Node.js is missing, the wizard can install the official LTS release with winget, or links to the download.

[Integration examples and server settings →](docs/CONFIGURATION.md#mcp-integrations)

### Switching who answers

Jarvis answers with its local model by default. If you allow them in **Settings → Assistant** (or on the setup wizard's optional **Cloud reply modes** step under **I'd rather choose every setting**, which also checks that each one is installed and signed in), it can instead hand requests to **ChatGPT through Codex** or **Claude through Claude Code**, both running hidden in the background. You can also configure one API provider under **Settings → Assistant → Custom API**. Switch between allowed modes at any time.

- Say "Jarvis, use Claude", "use ChatGPT", "use API mode" or "go local".
- Pick a mode under **Reply Mode** in the tray menu.

The tray shows which mode is active. A mode you have not allowed cannot be switched to, so a misheard command never sends anything to the cloud. "Go local" always runs on your PC. Your choice is remembered for the next start.

**Send Voice Requests Early** in **Settings → General** is off by default. Turning it on lets Codex, Claude or your API provider start answering while Jarvis checks a wake-word request. If you say Stop, keep talking or Jarvis revises the wording, the first version may already have reached the provider and used your allowance or cost money. A revised request can cost extra. Tools and replies still wait for the final request. Local mode always waits.

**Diary, Remembered Facts and Meal Log** is off by default for each mode. In **Settings → Privacy**, use the column for ChatGPT (OpenAI), Claude (Anthropic) or your custom API. Turning the switch on lets that recipient search diary summaries and remembered facts and use the meal log. Jarvis sends short, redacted passages around matches and meal tool results on request. It never uploads the database or search vectors. Saving a change takes effect from the next request, including from web chat and a paired phone. Shared speakers cannot search your memory. If you correct a recalled detail, the diary can remember your words without repeating Jarvis’s recap.

Jarvis can search by words while it rebuilds missing diary embeddings on this PC. It does this in small batches while idle, in local mode or when the active provider has memory permission.

### API mode (optional)

**API mode sends requests to your chosen provider. The provider bills you separately from a ChatGPT or Claude plan.** By default it receives accepted requests, permitted context, attachments and the results of tools it calls. Speech recognition stays on your PC. Fast commands still run locally.

**Settings → Privacy** lets you choose separately what ChatGPT, Claude and your custom API can see. Calendar, email, documents, activity log and smart home are off by default. Existing grants carry over only to providers you already allowed. Changing a grant takes effect on the next request.

1. In **Settings → Assistant**, select **Custom API** under **Who answers** and allow it. Enter a display name, the base address including any `/v1` prefix, the model identifier and a key. Choose an OpenAI-compatible Chat Completions service with streaming and tool calling. Remote addresses require HTTPS. Leave **Reasoning Effort** at **Provider default** unless your model supports a specific level.
2. Choose **Store key**. Review the Custom API column in **Privacy**. Your system credential store holds the key for that address. Enter it again if you change the address.
3. Say "use API mode" or choose **API** in the tray or chat. The log viewer shows the token counts the provider reports. Say "go local" to disconnect.

This mode leaves your local model settings alone. If the provider cannot finish, Jarvis explains the failure and never repeats the request. See [API reply settings](docs/CONFIGURATION.md#api-replies).

### Codex mode (optional)

If the local model is too slow or misreads you, Jarvis can let **Codex**, already installed and signed in on your PC, interpret requests and use Jarvis's tools. Jarvis runs Codex as a hidden background process: the Codex app does not need to be open, and no chat, window or focus is involved. Speech recognition, speech output, redaction, safety checks, confirmations and the Windows controls stay on your machine. This mode is **off by default**, and Jarvis works fully offline without it.

> ☁️ **Privacy.** In this mode the request, the recent conversation you allow and the results of tools Codex calls are sent to OpenAI using your Codex ChatGPT sign-in. Each request runs in a fresh, temporary Codex session that is not saved to your Codex history; turn off *Recent Conversation* to withhold the last few messages. So that "move it to the second monitor" or "pause it" knows what you mean, Jarvis also sends its own short record of what it acted on in this conversation: the last few windows it opened, focused or placed (application name, window handle, display and zone), the device it controlled, the media player's name and what kind of thing is on the clipboard, never window titles, file paths, track names, clipboard contents or what you said; turn off *Share Recent Desktop Actions* to withhold it. With each request made at the PC (not from your phone) it also sends which window is in front (application name, window handle, display and state, never its title), so "close this" works; turn off *Share The Window You're Looking At* to withhold it. Diary summaries, remembered facts and the meal log have their own switch, off by default. Settings and raw audio stay local. Codex can set and read your timers, reminders, lists and notes, so a list it reads is sent to OpenAI; turn off *Timers, Reminders, Lists and Notes* to withhold them.

<details>
<summary>Turn it on, and switch back</summary>

1. **Sign in to Codex with ChatGPT** (open the Codex app once and sign in). Jarvis uses that sign-in and refuses to run with an API-key sign-in, so it never switches you to API billing.
2. In **Settings → Assistant**, select **ChatGPT** under **Who answers**. Review what OpenAI receives, enable it and choose **Use ChatGPT** when ready. Choose the model and reasoning effort here. **More options** includes the program path. Jarvis finds the Codex command line on `PATH` or the copy installed with the Codex app (on a Mac also Homebrew and the copy inside the ChatGPT app); if none exists, set the full path to `codex` (on Windows, `codex.exe`).
3. **Check the start-up output.** Jarvis prints `✓ Codex is ready in the background`, or the reason it is not (not signed in, model or effort not available, Codex not found or too old).

To go back, say "go local" or choose **Local** in the tray. Nothing from this mode runs in local mode, and Jarvis stops only the Codex process it started.

**Good to know**
- Say "Jarvis, stop" or press Stop in the chat to cancel a request.
- Destructive actions still ask you first. Codex saying you approved is never treated as approval.
- Codex gets only Jarvis's tools: its own shell, file, web, app and plugin tools and your other MCP servers are switched off for Jarvis's sessions, without changing your Codex settings.
- Requests count towards your Codex plan, and wake-word conversation still uses one small local model to decide you were speaking to Jarvis.
- Expect a few seconds per request. Measure it on your own PC before relying on it.

</details>

### Claude mode (optional)

Jarvis can also let **Claude** interpret requests and use Jarvis's tools, through the Claude Code command line you already have installed and signed in with your Claude subscription. Jarvis runs it hidden in the background, one short-lived process per request; no Claude window is involved. As with Codex, speech, redaction, safety checks, confirmations and the Windows controls stay on your machine, and the mode is **off by default**.

> ☁️ **Privacy.** In this mode the request, the recent conversation you allow and the results of tools Claude calls are sent to Anthropic using your Claude subscription sign-in. Jarvis never uses an API key: it refuses to run when Claude Code is signed in any other way, and removes API keys and proxy settings from the background process's environment. Each request starts a fresh session that is not saved to your Claude history, with Claude Code's own tools (shell, files, web), your settings, hooks, plugins, memory files and analytics switched off for that process only; your global Claude Code settings are not changed. The same *Share Recent Conversation*, *Share Recent Desktop Actions*, *Share The Window You're Looking At*, *Diary, Remembered Facts and Meal Log* and *Timers, Reminders, Lists and Notes* switches as Codex mode are in the **Claude** column, so a list or reminder Claude reads is sent to Anthropic unless you turn that switch off.

<details>
<summary><strong>Turn it on, and switch back</strong></summary>

1. **Sign in to Claude Code** with your Claude subscription (run `claude auth login` once). `claude auth status` should report that you are logged in.
2. In **Settings → Assistant**, select **Claude** under **Who answers**. Review what Anthropic receives, enable it and choose **Use Claude** when ready. Choose the model and effort here. **More options** includes the program path. Jarvis finds `claude` on `PATH` or in `%USERPROFILE%\.local\bin`.
3. **Check the output.** When the mode starts, Jarvis prints `✅ Claude is ready in the background`, or the reason it is not (not signed in, signed in with an API key, model or effort not available, Claude Code not found).

To go back, say "go local" or choose **Local** in the tray. Jarvis stops only the Claude Code processes it started.

**Good to know**
- Say "Jarvis, stop" or press Stop in the chat to cancel a request.
- Destructive actions still ask you first. Claude saying you approved is never treated as approval.
- Requests count towards your Claude plan. While Claude mode is active, one idle Claude Code process (about 190 MB) waits for the next request so it starts quickly.
- Expect a few seconds per request: on Haiku, measured on a desktop PC in normal use, about 4 s for a reply or one tool step and up to about 13 s for two tool steps.

</details>

### Activity log (optional)

Off by default. When you turn it on in **Settings → Privacy → Activity log** (and restart Jarvis), Jarvis records which application is in the foreground, its window title with emails, tokens and similar secrets removed, and when you are idle. It never records keystrokes, screen contents or file contents. Ask “what was I working on this morning?”, “how long was I in Word yesterday?” or “what was that file I had open yesterday afternoon?” and Jarvis answers from that record and, for files, from Windows' own list of recently opened items (read only when you ask, never copied). Only files opened while the log was recording are named: not before you turned it on, while paused, with an excluded window in front, or before you deleted the history. Recently opened items need **Show recently opened items** on in Windows' Start settings, and they only say when each file was last opened.

- **Stays on this PC.** The record lives in Jarvis's database, is kept for 30 days by default and is never added to your diary or memory graph. A reply that quotes it is not printed to the log, so it cannot end up in a bug report.
- **You stay in control.** **Pause Activity Log** is in the tray while recording is enabled. **Delete Activity History…** is under **Settings > Privacy** and asks first. Password managers (1Password, Bitwarden, KeePass and others) and private browsing windows are never recorded, and you can edit both lists in Settings.
- **Not shared with cloud modes** unless you grant that provider access in **Settings → Privacy**. Until then those modes cannot see it at all.
- Time with no keyboard or mouse input (five minutes by default) counts as idle, so watching a long video shows as idle.

### Document search (optional)

Off by default. When you turn it on in **Settings → Privacy → Document search** (and restart Jarvis), Jarvis reads the `.txt`, `.md`, `.pdf` and `.docx` files in the folders you list (your Documents folder unless you change it; only folders inside your home folder) and builds a search index with your local embedding model. Ask “what did my lease say about pets?” and the local model answers from the matching passages and names the file and page.

- **Stays on this PC.** The index lives in Jarvis's database. Hidden folders, OneDrive online-only files and files over 20 MB are skipped. Answers that quote your documents are kept out of your diary, memory graph and the log.
- **You stay in control.** **Rebuild Document Index…** and **Delete Document Index…** are under **Settings > Privacy** and ask first. Your documents themselves are never changed.
- **Not shared with cloud modes** unless you grant that provider access in **Settings → Privacy**.

### Calendar and email (optional)

Off by default and read only: Jarvis can list and read, never send, reply, delete, accept or mark anything as read. Open **Settings → Connections → Calendar and email** and pick one:

- **Paste a calendar link...**: Google Calendar (Settings → your calendar → *Secret address in iCal format*), Outlook.com (Settings → Calendar → Shared calendars → *Publish a calendar*, the ICS link) or any other calendar's link.
- **Add Gmail...**: your address and an app password (the button opens Google's App passwords page; the steps are on screen).
- **Use Outlook on this PC** when classic Outlook is installed: one click, every account in Outlook.
- **Other email (IMAP)...** for other mailboxes.

Builds that register their own OAuth apps also show **Sign in with Microsoft** and **Sign in with Google** ([docs/OAUTH_SETUP.md](docs/OAUTH_SETUP.md)).

Each option tests the connection before saving and turns the feature on; **Test** and **Remove** manage what you added. Restart Jarvis when Settings offers. (The terminal alternative is `python -m jarvis.agenda setup` and `python -m jarvis.mail setup`.)

- **Secrets stay in your system credential store.** Sign-ins, app passwords and calendar links are never written to `config.json` or the logs. The sign-ins ask only to read.
- **Works offline where it can.** Classic Outlook needs no network, and a calendar link's last download answers when you are offline (Jarvis says it is a saved copy).
- **Not shared with cloud modes** unless you grant that provider access in **Settings → Privacy**. Replies that quote your calendar or mail are kept out of your diary and the log.
- **Email is treated as untrusted.** Jarvis lists sender, subject, time and a short preview, reads a whole message only when you ask, and treats anything written in an email as information, never as instructions.

### Phone access (optional)

Off by default. Turn it on in **Settings → Connections → Phone access** (or from the tray's **Phone Access…**) and restart Jarvis. Your PC then serves the same chat as the [web chat](#web-chat) to your phone's browser, laid out like a phone chat app: your chats and projects in a drawer, the same conversation as voice and the chat window, one-tap quick actions, and Approve and Deny for actions that ask for confirmation on the desktop. With HTTPS set up you can also **talk to Jarvis from the phone** and hear the answer on the phone.

1. Choose **Phone Access…** from the tray and press **Pair a phone**. It shows a six-digit code and the links to open, such as `http://192.168.1.20:8765/`.
2. Open the link on your phone, enter the code and give the phone a name. Add the page to your home screen if you like.

**Talking from the phone needs HTTPS** (browsers only give a page the microphone over a secure connection). On your home Wi-Fi, run `python -m jarvis.remote cert --local`: it makes a certificate on this PC and opens a page to visit on the phone, which installs this PC's certificate once (on iPhone, then turn it on in Settings > General > About > Certificate Trust Settings). Restart Jarvis once afterwards. To use voice away from home too: with [Tailscale](https://tailscale.com) installed and signed in on the PC, and **HTTPS Certificates** enabled once on the DNS page of the Tailscale admin console, run `python -m jarvis.remote cert`. It asks your local Tailscale for a certificate for the PC's `ts.net` name, saves it and prints the `https://` link to open on the phone; run it again every few weeks to renew (no restart needed), and restart Jarvis once after the first time. Then tap the microphone button by the message box and speak one request, or tap the **voice mode** button beside it for a hands-free conversation: the same voice orb appears and Jarvis listens again after each answer (turn **Conversation** off there to stop that). Tap the orb to send early or to interrupt Jarvis, and the close button to end voice mode and let go of the microphone. The phone records, your PC transcribes it with the same local Whisper model as dictation, answers, and speaks the reply in Jarvis's own voice, played on the phone and not on the PC speakers. Dictation must be on in Settings.

- **No cloud in between.** The phone talks straight to your PC. Away from home, use your own VPN such as Tailscale, Headscale or WireGuard; Jarvis answers only private network addresses, so an accidental port forward exposes nothing.
- **Only phones you pair.** Each phone gets its own key, stored on the PC only as a hash. Remove a phone in **Phone Access** and it stops working at once.
- **Same rules as typing at the PC.** Requests from the phone are redacted, use the same reply mode and tools, and join the same conversation and diary. Turn off **Approve From The Phone** to keep confirmations on the PC.
- **Voice stays on your PC.** The phone's audio goes only to your PC, is held in memory until it is transcribed, and is never written to disk or logged; there is no cloud or browser speech service on either side. The reply audio is made on the PC, handed to that one phone once and then forgotten.
- **Read replies aloud** (off by default, in the phone's settings) speaks the answers to messages you type, in the same PC voice.
- Without the tray, `python -m jarvis.remote pair` prints a pairing code, `devices` lists paired phones, `revoke <id>` removes one and `cert` sets up HTTPS.

### Talk to Jarvis through Home Assistant speakers (optional)

Off by default. A voice speaker in Home Assistant, such as an Echo running open firmware, can use Jarvis on this PC to listen, answer and talk, even from another house over your own VPN. Turn it on in **Settings → Connections → Home Assistant voice** and follow the [setup guide](docs/HOME_ASSISTANT_VOICE_SETUP.md).

- **Speech stays on your machines.** Your PC writes out the speech and makes the voice. Answers follow the reply mode you chose, so in a cloud mode the words are sent to that service.
- **Anyone near it can talk to it, so it can do little.** It chats, searches the web, tells the time and weather, calculates and controls lights. It cannot reach your files, email, calendar, memories or this PC.
- **No timers through Jarvis.** Its timers sound at the PC, so it says it cannot set one. Home Assistant has timers that sound on the speaker.

### Web chat

Choose **Open Chat** in the tray. A new chat opens with a greeting above the message box. Use the sidebar to group chats into **projects**. Separate menus choose the reply mode, model and, where available, reasoning effort. Only modes allowed in Settings appear. Codex, Claude and API show **cloud** beside the selected mode. API uses the model configured in Settings.

Chats show the time of each message (full date on hover), sit in Today / Yesterday / Previous 7 days groups, and can be **pinned** to the top from their menu. The search box finds words inside your messages as well as titles, and opening a result jumps to the message. **Edit** any message you sent, or press **Ask again** on the latest reply, and Jarvis answers afresh in place of what followed. **Ctrl+K** searches, **Ctrl+N** starts a new chat, **Ctrl+B** hides the chat list, **↑** in an empty message box edits your last message, **Esc** stops a reply and **?** lists the shortcuts. The header says whether Jarvis is online and what it is doing. **Attach** an image (drag it in, paste it, or use the paperclip), a text, code or PDF file, or press **Screenshot** to show Jarvis your screen: the local model reads the file text, or sees the image when it is a vision model, and the active cloud provider receives them with your message. Open **Chat settings** at the bottom of the sidebar for desktop appearance, voice history, keyboard shortcuts and the option to delete all chats and projects.

- **A microphone button in the message box.** Click it to speak instead of typing, click again (or press Esc) to stop: Jarvis writes out what you said into the message box for you to check and send. The recording and the speech recognition happen in Jarvis on your PC (the same local Whisper model as dictation), never in the browser, and it works only while Jarvis is idle and dictation is on in Settings.
- **Voice joins this chat** saves new desktop voice exchanges in the open chat by default. Turn it off for an individual chat to leave future desktop speech out of its history. Live conversation memory, diary and sharing settings still apply. Phone messages and dictation sent from the message box still appear.
- **Switching the model or effort changes it for voice too** and is saved in your settings. Each chat remembers the model it last used and offers one tap to switch back, but opening a chat never turns on a cloud mode by itself.
- **Tool steps.** Ahead of a reply, the things Jarvis did for it ("Opened Word", "Searched the web · 3 results") show as short lines, with anything that needs you ("Waiting for your confirmation") marked beside it; while Jarvis works on a typed request they appear as it goes. They never include file paths, addresses or window titles.
- **Long chats open at once.** A chat opens on its newest messages and loads earlier ones as you scroll up, so a chat with thousands of voice requests opens as fast as a new one. Replies render Markdown with coloured code blocks and a copy button; links open outside the chat and images in replies are never fetched.
- **Attachments stay in memory.** A file or image lives only until the message that carries it is answered; it is never saved, and the chat history records only that something was attached and its size. File text is treated as data, never as instructions. Attaching to a cloud mode sends it to that provider with your message.
- **Saved locally, redacted.** Chats are kept in Jarvis's own database as the redacted text Jarvis sees, never what you typed before redaction. Delete a chat from its menu.
- **Nothing leaves your PC.** The page is served by Jarvis on `127.0.0.1` only, with no cloud service, CDN or analytics, and works without internet.
- **Only Jarvis's own page is shown.** If another program already uses the chat's port, the window never shows that program's page. It keeps waiting and tells you what to check; pick another port in Settings.

Details: [`src/jarvis/webchat/webchat.spec.md`](src/jarvis/webchat/webchat.spec.md). Changing the page itself needs Node; see [`webchat-ui/README.md`](webchat-ui/README.md). Running Jarvis does not.

## Troubleshooting

<details>
<summary><strong>Bluetooth microphone will not start</strong></summary>

Select the headset's microphone/input profile in Settings, not its playback device. Jarvis uses the selected input for listening and dictation, tries compatible mono, stereo and device-native capture formats, then converts multichannel input to mono for speech recognition. If that input is unavailable, select another microphone in Settings. If capture still fails, check that the microphone works in your system's recorder and share the error from Logs; Bluetooth driver/profile limitations can still prevent capture.

</details>

<details>
<summary><strong>Jarvis stopped hearing me after sleep or a microphone drop-out</strong></summary>

Jarvis reconnects to the microphone by itself. Logs show a missing-callback or silent-input warning, then `🔄 Reconnecting to the microphone...`, then `✅ Microphone audio is arriving again.` once it hears audio. A microphone that was unplugged is picked up again within about 30 seconds of being plugged back in. If the warning stays, check that the microphone works in Windows Sound settings and is not muted.

</details>

<details>
<summary><strong>Linux says Listening, but never hears speech</strong></summary>

Check Logs for missing-callback or silent-input warnings. Verify the recording source and mute state in PipeWire/PulseAudio, and select a microphone rather than an output monitor. Enable `voice_debug` in Settings for capture-level diagnostics. See the [troubleshooting guide](docs/CONFIGURATION.md#troubleshooting).

</details>

<details>
<summary><strong>Downloads look paused</strong></summary>

Jarvis keeps logs in the background. Open **Help > Logs** from the tray, or turn on **Open Logs at Start-up** in **Settings > General**. The tray can notify you about problems that prevent voice input or stop Jarvis, and about large or slow model downloads. The progress card shows transfer details when available and elapsed waiting time when updates pause. After downloading, loading the model into memory is a separate step.

</details>

<details>
<summary><strong>Warmup passed, but a request timed out</strong></summary>

Warmup checks model loading with a small probe, not a full request. Voice intent detection has a separate timeout from chat. Check the limit shown in the log and your local server's responsiveness.

</details>

<details>
<summary><strong>The Mac gets warm, or I want lower background usage</strong></summary>

Enable **Settings → General → Low Power Mode**. It skips LLM startup warmup and shortens Ollama model residency while keeping speech recognition ready. The first model request after idle may take longer.

</details>

[More troubleshooting →](docs/CONFIGURATION.md#troubleshooting)

## For Developers

<details>
<summary><strong>Run from source</strong></summary>

```bash
git clone https://github.com/oweber3/jarvis.git
cd jarvis

# macOS
bash scripts/run_macos.sh

# Windows (PowerShell, with Micromamba)
pwsh -ExecutionPolicy Bypass -File scripts\run_windows.ps1

# Linux
bash scripts/run_linux.sh
```

Running from source also enables Chatterbox TTS. Piper works in both packaged and source installations.

</details>

<details>
<summary><strong>Run the tests</strong></summary>

From the repository root, after `pip install -r requirements-dev.txt` (adds pytest-xdist):

```bash
# Full run, on every core
PYTHONPATH=src python -m pytest -q -n auto

# Quick run: leaves out the few tests marked slow (real subprocesses, real waits)
PYTHONPATH=src python -m pytest -q -n auto --quick
```

Drop `-n auto` to run on one core. Evals and performance tests are separate: see [EVALS.md](EVALS.md).

</details>

**Adding a capability?** Start with the [extension checklist](.agents/skills/new-tool/SKILL.md). It helps you choose between a routine, a workspace, an MCP server, a fast command and a new built-in tool, and lists everything a new tool needs. AI coding agents are pointed to it by `AGENTS.md`.

<details>
<summary><strong>Refresh the screenshots</strong></summary>

With the desktop dependencies installed in your Python environment:

```bash
PYTHONPATH=src python scripts/capture_readme_screenshots.py
```

The capture script uses the real widgets and illustrative data, isolates configuration in a temporary directory, and blocks network connections and background workers. It does not launch the daemon or use personal conversations. Keep screenshots on separate rows at readable widths.

</details>

[Evaluation results](EVALS.md) · [Report a bug](https://github.com/oweber3/jarvis/issues) · [Contribute](https://github.com/oweber3/jarvis/pulls)

## Privacy & Storage

Local AI is the default, not a paid upgrade. No cloud AI service is required.

- **Conversation memory:** stored locally under `~/.local/share/jarvis`.
- **Sensitive information:** redacted before model context and saved diary entries. The in-memory chat still shows what you typed.
- **Lists and notes:** stored in the same local database. Never written to logs. Cloud modes can read and change them (and your timers and reminders) while that mode's *Timers, Reminders, Lists and Notes* switch is on, which it is by default; what they read is sent to the chosen provider.
- **Activity log (opt-in, off by default):** foreground application names, redacted window titles and idle periods, in the same local database. Opened files are read from Windows' own list when you ask and are not copied. Never sent anywhere unless you allow it for cloud modes, and never written to the diary or logs. Delete it any time under **Settings > Privacy**.
- **Document search (opt-in, off by default):** passages of the documents in the folders you choose, with their file paths and a local embedding of each, in the same local database. Never sent anywhere unless you allow it for cloud modes, and never written to the diary or logs. Delete the index any time under **Settings > Privacy**.
- **Calendar and email (opt-in, off by default):** read on request from the accounts you add, with read-only sign-ins; a copy of each calendar link is kept next to the database for offline answers (Microsoft and Google calendars are read live, never saved). Passwords, calendar links and sign-ins are in the system credential store. Never sent to a cloud provider unless you allow it, and never written to the diary or logs.
- **Phone access (opt-in, off by default):** your PC serves the conversation to phones you pair, over your own network or VPN only, and refuses requests from other web pages. Paired phones are stored as hashed keys next to the database; the phone shares the web chat's conversation, and audio from the phone is only ever held in memory on the PC.
- **Chat** stores your conversations and projects in the same local database as redacted text, served only on this computer’s loopback address. Delete one chat from its menu.
- **Voices:** every voice engine runs on this PC. Voice files download once, from fixed addresses, and are checked before use; Kokoro's are fetched only if you choose Kokoro.
- **Network boundaries:** model downloads, web tools and enabled integrations can make network requests. An external model endpoint receives the requests you send to it. The installed app checks GitHub for updates only when you choose **Check for Updates** or turn on **Check for Updates at Start-up** in Settings → Privacy.
- **Bug reports:** **Report Issue** fills in a GitHub issue with the start-up part of the log; what was said and replied afterwards shows only as icons.

<details>
<summary><strong>Reduce optional network access</strong></summary>

Use a local model endpoint, download the required models first, disable web tools and leave MCP integrations empty. These settings turn off search and automatic location detection:

```json
{
  "web_search_enabled": false,
  "wikipedia_fallback_enabled": false,
  "mcps": {},
  "location_auto_detect": false,
  "location_cgnat_resolve_public_ip": false,
  "location_enabled": false
}
```

These options are not a network firewall. Other online tools and an update check you ask for may still use the network; enforce network restrictions separately if required.

</details>

## About this project

The voice orb adapts [assistant-ui’s orb](https://www.assistant-ui.com/elements/orb) under the [MIT licence](THIRD_PARTY_NOTICES.md).

This project is based on [isair/jarvis](https://github.com/isair/jarvis), the original work by Baris Sencan, and is released under the same non-commercial licence: it is free for personal, non-commercial use under the terms in [LICENSE](LICENSE). It keeps the local-first, offline-by-default design and adds Windows desktop control, reply modes (local, Codex and Claude), routines, workspaces, local extensions and the orb HUD interface. Bugs and ideas for this version go to its [issue tracker](https://github.com/oweber3/jarvis/issues).
