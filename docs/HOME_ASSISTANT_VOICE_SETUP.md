# Talk to Jarvis through Home Assistant speakers

A voice speaker in Home Assistant, such as an Echo running open firmware, can use Jarvis on your PC to listen, answer and talk. Home Assistant can be in another house: the two find each other over Tailscale.

You need Home Assistant OS, the speaker already added to Home Assistant, and the PC on with Jarvis running. Do the Tailscale sign-ins yourself.

## 1. Update Home Assistant

Home Assistant published a [critical security update](https://www.home-assistant.io/blog/2026/12/11/critical-security-update-in-home-assistant-2026-12-2/) in 2026.12.2. Install that version or a later one first, in **Settings > System > Updates**.

## 2. Put both sides on Tailscale

1. **PC**: install [Tailscale](https://tailscale.com/download) and sign in. Note its address, which starts with `100.`.
2. **Home Assistant**: open the app (add-on) store in **Settings**, find **Tailscale**, install and start it, then choose **Open Web UI** and sign in to the same account.
3. In that app's configuration, leave **userspace networking** off. When it is on, Home Assistant cannot reach the PC.

If both are in the same house you can skip Tailscale and use the PC's home address, but the traffic is then not encrypted on your network.

## 3. Turn on the link in Jarvis

1. In **Settings > Connections > Home Assistant voice**, turn on **Answer Home Assistant Speakers**.
2. Choose a **Speaker Voice**, and type the town the speaker is in under **Speaker Location**.
3. Check that dictation is on, because Jarvis uses its speech model.
4. For lights, connect the smart home in Jarvis too ([guide](SMART_HOME_SETUP.md)). In Codex or Claude mode also turn on sharing the smart home with the cloud.
5. Restart Jarvis. If Windows Firewall asks, allow it on **private** networks. If Home Assistant cannot connect later, allow incoming TCP port 8771 for private networks in Windows Defender Firewall. Do not forward this port on your router.

## 4. Add Jarvis to Home Assistant

1. Copy the folder `integrations/home_assistant/custom_components/jarvis` from this repository into Home Assistant's `config/custom_components/`, so that `config/custom_components/jarvis/manifest.json` exists. The **Samba share** or **Studio Code Server** app can do this.
2. Restart Home Assistant.
3. On the PC, open a terminal in the Jarvis folder and run:

   ```bash
   PYTHONPATH=src .mamba_env/python.exe -m jarvis.voice_link pair
   ```

   In PowerShell: `$env:PYTHONPATH="src"; .\.mamba_env\python.exe -m jarvis.voice_link pair`. It shows a code that works once, for five minutes.
4. In Home Assistant: **Settings > Devices & services > Add integration > Jarvis**. Enter the PC's `100.` address, port `8771` and the code.

## 5. Choose Jarvis for the speaker

1. **Settings > Voice assistants > Add assistant**. Pick English.
2. Choose **Jarvis** for the conversation agent, for speech-to-text and for text-to-speech. You can pick another voice there; otherwise it uses the one from Jarvis's settings.
3. Decide on **Prefer handling commands locally**:
   - **On**: Home Assistant tries each command first, so it can run its own timers, which sound on the speaker, and control everything you exposed to Assist. Check **Voice assistants > Expose** and remove locks, garage doors, gates, alarms, scripts and to-do lists, because anyone near the speaker can use them and Jarvis's own limits do not apply to what Home Assistant handles itself.
   - **Off**: everything goes to Jarvis.
4. Open the speaker's device page and select this assistant.

Before trying the speaker, type to the assistant from Home Assistant's own Assist window.

## What it can do

Anyone near the speaker can talk to it, so Jarvis only chats, answers questions, searches the web, tells the time and weather, calculates and controls lights. It cannot reach files, email, calendars, your PC or anything Jarvis remembers about you, and what is said there is not added to your diary.

- **Timers**: Jarvis's own timers sound at the PC, so it says it cannot set one. Use Home Assistant's, as above.
- **Privacy**: the PC writes out the speech and makes the voice. With Codex or Claude as Jarvis's reply mode, the words are sent to that service. Home Assistant can keep recent conversations in the assistant's debug view.
- **The PC must be awake.** When it is asleep, the speaker cannot use Jarvis.

## If it does not work

| What happens | What to check |
|--------------|---------------|
| Home Assistant gets no answer from Jarvis | Jarvis is running, the link is on, Tailscale is connected on both sides, userspace networking is off, the firewall allows port 8771 |
| The code is refused | It lasts five minutes and works once; five wrong tries end it. Get a new one |
| The speaker hears you but nothing comes back | Home Assistant's log names the reason, such as dictation being off or no voice on the PC |
| "Jarvis is busy" | Jarvis answers one request at a time and someone else is using it |
| Home Assistant asks to pair again | The pairing was removed on the PC |

`python -m jarvis.voice_link devices` lists what is paired and `revoke <id>` removes one at once.
