# Live Phone Calls

Call your own phone number and talk to Jarvis. Twilio answers the call, turns
your speech into text, and reads Jarvis's reply aloud. You can keep talking
back and forth on the same call, and Jarvis remembers what was said earlier
in the call.

## What you need

- A [Twilio](https://www.twilio.com/) account and a phone number that can
  take voice calls.
- OpenJarvis running with a model (`jarvis doctor` should show a working
  engine).
- A public HTTPS address for your OpenJarvis server, so Twilio can reach it.
  A tunnel such as `ngrok http 8000` works for a home computer.

## Setup

1. Install the Twilio and server extras:

    ```bash
    uv sync --extra channel-twilio --extra server
    ```

2. Set these environment variables (for example in your shell profile):

    ```bash
    export TWILIO_AUTH_TOKEN="your-twilio-auth-token"
    export TWILIO_VOICE_ALLOWED_CALLERS="+15551234567"
    ```

    `TWILIO_VOICE_ALLOWED_CALLERS` is the list of phone numbers allowed to
    talk to Jarvis, separated by commas. Jarvis can read your email, calendar
    and files, so **every other caller is refused**. If the list is empty, all
    calls are refused.

3. Start the server and your tunnel:

    ```bash
    jarvis serve --port 8000
    ngrok http 8000
    ```

4. In the Twilio console, open your phone number and under **Voice
   Configuration → A call comes in**, choose **Webhook**, method **POST**,
   and enter:

    ```
    https://<your-tunnel-host>/webhooks/twilio/voice
    ```

5. Call the number from an allowed phone. Say "goodbye" to hang up.

## Optional settings

| Variable | Default | What it does |
|---|---|---|
| `TWILIO_VOICE_GREETING` | `Hi, this is Jarvis. How can I help?` | What Jarvis says when it picks up |
| `TWILIO_VOICE_NAME` | `Polly.Matthew` | Twilio voice used to speak (e.g. `Polly.Joanna`) |
| `TWILIO_VOICE_LANGUAGE` | `en-US` | Language for speech recognition |

## How it works

- `POST /webhooks/twilio/voice` answers the call and starts listening.
- `POST /webhooks/twilio/voice/gather` receives what you said and starts
  Jarvis thinking in the background.
- `POST /webhooks/twilio/voice/poll` keeps the call waiting ("One moment…")
  until the answer is ready, so long agent runs don't drop the call.

Every request is checked against Twilio's signature using your auth token,
including when the server sits behind a tunnel or reverse proxy.
