# Teletext

Each channel can carry a teletext service: your own pages, plus pages that Lulzycast
writes and keeps up to date (TV guide, recently played, weather, quiz, now-playing
subtitles). Viewers press TEXT on the remote and enter a page number.

## Your own pages: `/etc/lulzycast/teletext.t42`

On first install, `install.sh` copies `config/teletext.example.t42` to
`/etc/lulzycast/teletext.t42`. That file holds the home page, **100**. It's an example:
a title bar with your `network_name`, a short greeting and an index of the other pages.
After the first install it belongs to you, and upgrades never overwrite it. The channels
re-read it within a second of a change, with no restart.

The file is plain T42: 42-byte teletext packets, one per row, one page after another.
It can hold more than one page (any of 100-899). Keep clear of the page numbers that
Lulzycast generates (see the table below).

### Option 1: rebuild page 100 from your config (easiest)

```sh
sudo /opt/lulzycast/bin/make_home_page.py
```

This writes `/etc/lulzycast/teletext.t42` with:

- **Your logo** at the top, if `/etc/lulzycast/teletext_logo.json` exists (see below).
  Otherwise a title bar with `teletext.header` or `network_name`.
- **Your greeting** from `/etc/lulzycast/home_page.txt`, if it exists: up to 12 lines of
  up to 40 characters. Otherwise a short default. Or pass `--text myfile.txt`.
- **An index** built from channels.json: every channel with a `teletext_guide_page`,
  then whichever of the TV guide, recently played, weather, quiz and subtitles is
  switched on. The coloured keys go to the first four of those.

Run it again after changing channels, page numbers, the logo or the greeting.
It overwrites the file, so copy it first if you've edited it by hand.

### Option 2: design pages in a teletext editor

Any teletext editor that saves raw T42 (42-byte packets) will do. Put the page(s) in
`/etc/lulzycast/teletext.t42`, set the magazine and page in each header packet to the
number you want, and keep the coloured-key links (packet X/27) if you use them.
Teletext Level 1 is supported: colours, block graphics, double height, flash,
conceal and boxes.

## Logo: `/etc/lulzycast/teletext_logo.json` (optional)

```json
{
  "name": "Example",
  "small": [
    "##..##.#####.##....##.....####.",
    "##..##.##....##....##....##..##",
    "######.####..##....##....##..##",
    "######.####..##....##....##..##",
    "##..##.##....##....##....##..##",
    "##..##.#####.#####.#####..####."
  ],
  "big": ["15 rows like the ones above, all the same length, up to 76 characters"],
  "big_caption": "TELEVISION"
}
```

- `#` is a lit pixel and `.` is an unlit one, in teletext block-graphic pixels.
  Each character cell is 2 pixels wide and 3 tall. The pixels are slightly wider than
  they are tall, so draw letters a little narrower than they look on paper.
- **`small`:** 6 rows (2 text rows), up to 60 wide. It goes in the blue title bar of every
  generated page, with the title beside it. Without `small`, title bars use a plain
  double-height title instead.
- **`big` and `big_caption`:** 15 rows (5 text rows), up to 76 wide. They go on page 100
  (`make_home_page.py`), with the caption spaced out underneath.
- **`name`:** your station name, dropped from the front of channel names in the title bar, since the logo
  already shows it. With `"name": "Example"`, "Example Rock" shows as ROCK.

The generated pages pick up changes to this file by themselves. Re-run
`make_home_page.py` for page 100.

## Pages Lulzycast generates

| Pages | What | Switch on in channels.json |
|---|---|---|
| each channel's `teletext_guide_page` (e.g. 101) | today's programmes for that channel | `"teletext_guide_page": 101` on the channel |
| 200, 210-266 | 7-day schedule: index and one page per channel per day | `teletext.schedule` (on by default; `page`) |
| guide page + 10 (e.g. 111) | recently played: the last songs, NOW and NEW tags | `teletext.recently_played` (`offset`, `channels`) |
| 400, 401, 402 | weather map, capitals now, 5-day forecast (EU capitals, MET Norway data) | `weather` (`map_page`, `list_page`) |
| 700-730 | Pop Quiz: intro, 10 questions, right/wrong answer pages | `quiz` (`page`, `questions`, `title`, `file`) |
| 888 | now playing as teletext subtitles, per channel | `teletext.subtitles` (`page`) |

All of them come from the example config, `config/channels.json.example`. The guide
pages are rebuilt every 30 seconds and when the EPG or now-playing changes. The channels
pick them up live.

### Quiz questions: `/etc/lulzycast/quiz.json`

On first install this is a copy of `config/quiz.example.json` (3 sample questions).
Add your own in the same format:

```json
{"q": "Which instrument has 88 keys?", "answer": "Piano", "wrong": ["Organ", "Accordion", "Harp"]}
```

Each day the quiz picks a new set (up to `quiz.questions`, default 10) and shuffles the
answers. Keep questions under 150 characters and answers under 34.
