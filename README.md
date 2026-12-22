# Meeting Recorder for Ubuntu

- Records all audio using the PulseAudio monitor, saves as an `.ogg` file.
- Transcribes the file using an audio capable model via OpenRouter.
- Summarizes the transcript, extracts action items.

## Usage

```
$ bin/record
Recording to: Recordings/20261222-123743-meeting.ogg
Press 'q' to stop recording and save.
...
Saved recording: Recordings/20261222-123743-meeting.ogg
Transcribing Recordings/20261222-123743-meeting.ogg with google/gemini-3.8-flash...
Saved transcript: Recordings/20261222-123743-meeting.txt
Generating summary with google/gemini-3.5-flash...
Saved summary: Recordings/20261222-123743-meeting-summary.md

Files created:
  Recording: Recordings/20261222-123743-meeting.ogg (12.2 KiB)
  Transcript: Recordings/20261222-123743-meeting.txt (59 B)
  Summary: Recordings/20261222-123743-meeting-summary.md (279 B)
```
