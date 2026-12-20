# Quality-control checklist: episode 1

**5 English Words in a Funny Parrot Story | Day 1 (B1-B2)**

Automated checks: **some FAILED**

| Check | Result | Details |
|---|---|---|
| All five vocabulary words are correct | ✅ pass | Exhausted, Awkward, Generous, Whisper, Stubborn |
| Pronunciation data is complete (IPA, respelling, stress) | ✅ pass | Exhausted /ɪɡˈzɔːstɪd/ ig-ZAW-stid; Awkward /ˈɔːkwərd/ AWK-werd; Generous /ˈdʒenərəs/ JEN-er-us; Whisper /ˈwɪspər/ WIS-per; Stubborn /ˈstʌbərn/ STUB-ern |
| Story length is right for ~3 minutes | ✅ pass | 418 words |
| Every scene has a real visual (no placeholder cards) | ❌ FAIL | placeholders: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]; manual files: none |
| Stock assets have a recorded licence and credit | ✅ pass | 0 credit line(s); manual files to check yourself: none |
| Background music does not overpower narration | ✅ pass | music is 24.7 dB below narration (needs ≥ 10 dB) |
| Subtitles are synchronized and well-formed | ✅ pass | 0 problem(s); font Segoe UI Semibold 50 px with box |
| No black frames or rendering errors | ✅ pass | file opens: ffprobe read the file; no black segments: 0 black segment(s) ≥ 0.5 s: []; one clip per scene: 21 scenes |
| Export settings (1920x1080, 30 fps, H.264/AAC MP4) | ✅ pass | resolution 1920x1080: 1920x1080; 30 fps: 30.000 fps; H.264 video: h264; AAC audio: aac; MP4 container: mov,mp4,m4a,3gp,3g2,mj2 |
| Audio and visuals are synchronized; narration present | ✅ pass | audio and video same length (sync): video 480.00 s, audio 480.00 s; narration present for every subtitle: 98 cues, no dead air |
| Video duration is appropriate | ✅ pass | duration close to target: 8.00 min (target 8 min ± 10%); duration matches timeline: 480.00 s vs 480.00 s |
| Thumbnail is ready | ✅ pass | thumbnail.jpg 1280x720 |
| Title and description are ready | ✅ pass | title 55 chars; paste from video/youtube_description.txt |

## Checks for a person (tick when done)

- [ ] Pronunciation is accurate: listen to each word in the vocabulary section (Piper may misread respellings).
- [ ] Story is understandable and entertaining: watch the story section (4:25–7:25).
- [ ] Visuals match the narration: watch every scene; replace weak ones by putting a file in assets/manual/ (scene_NN.ext) and re-running assets + assemble.
- [ ] No inappropriate or copyrighted material: check every manual file and the music; stock files are listed in assets/asset_manifest.json.
- [ ] Subtitles are readable: look at video/qc_frames/ and a few minutes of the video.
- [ ] Thumbnail looks good at small size: open video/thumbnail.jpg.

## Fixing things by hand in Kdenlive

For corrections that are easier by hand (trimming a clip, swapping one shot, nudging a subtitle):
1. In Kdenlive, create a 1920x1080 / 30 fps project and import `episode_001.mp4` (or the separate scene clips in `video/clips/` plus `audio/mix.wav` for finer edits).
2. Import `subtitles/episode_001.srt` with Project → Subtitles → Import if you edit without burned-in text.
3. Render with the H.264/AAC MP4 profile at 1920x1080, 30 fps.

Re-running a stage (e.g. assets or assemble) is often faster than editing by hand.
