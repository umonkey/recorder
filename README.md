# Meeting Recorder for Ubuntu

- Records all audio using the PulseAudio monitor, saves as an `.ogg` file.
- Transcribes the file using an audio capable model via OpenRouter.
- Summarizes the transcript, extracts action items.

## Usage

Record and transcribe a call:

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

Transcribe a previously recorded file:

```
$ bin/record --transcribe data/20261217-130259-meeting.ogg
Audio is 22.4 MiB (> 10.0 MiB); splitting into 15-minute chunks...
✓ Uploading & processing chunk 1/7 (3.4 MiB) (4.6 MiB payload) with google/gemini-3.8-flash (73.6s)
✓ Uploading & processing chunk 2/7 (3.5 MiB) (4.6 MiB payload) with google/gemini-3.8-flash (59.6s)
✓ Uploading & processing chunk 3/7 (3.3 MiB) (4.4 MiB payload) with google/gemini-3.8-flash (54.8s)
✓ Uploading & processing chunk 4/7 (3.4 MiB) (4.6 MiB payload) with google/gemini-3.8-flash (43.5s)
✓ Uploading & processing chunk 5/7 (3.5 MiB) (4.6 MiB payload) with google/gemini-3.8-flash (31.1s)
✓ Uploading & processing chunk 6/7 (3.4 MiB) (4.5 MiB payload) with google/gemini-3.8-flash (58.3s)
✓ Uploading & processing chunk 7/7 (1.9 MiB) (2.5 MiB payload) with google/gemini-3.8-flash (31.6s)
Saved transcript: Recordings/20261217-130259-meeting.txt
✓ Generating summary with google/gemini-3.8-flash (15.3s)
Saved summary: Recordings/20261217-130259-meeting-summary.md

Files created:
  Recording: Recordings/20261217-130259-meeting.ogg (22.4 MiB)
  Transcript: Recordings/20261217-130259-meeting.txt (150.7 KiB)
  Summary: Recordings/20261217-130259-meeting-summary.md (2.0 KiB)
```
