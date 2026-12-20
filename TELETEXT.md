# Teletext

every channel can carry teletext, the old-school kind you get by pressing TEXT on the
remote. you make the pages, lulzycast broadcasts them.

## turning it on

in the settings page:

- **Settings → Teletext**: tick "Teletext on". set the clock time zone, and the name
  shown at the top of every page if you want something other than your network name
- **Channels → (a channel) → Teletext**: turn it off for any channel that shouldn't have it

then hit **Review & apply**. turning teletext on or off restarts the channels it affects.

## the example page

lulzycast comes with one example page, **100**. it says it's an example and lists the TV
guide pages. replace it with your own.

## making your own pages

1. get a teletext editor that saves **.t42** files. wxTED (Windows) is a popular one, and
   there are others
2. design your pages. start with **100**, that's the page TVs open first. you can make as
   many as you like, anything from 100 to 899
3. save them all into one .t42 file
4. upload it to the server as `/etc/lulzycast/teletext.t42`, replacing the example. for
   example from your PC:
   `scp mypages.t42 root@your-server:/etc/lulzycast/teletext.t42`

that's it. the channels notice the new file within a couple of seconds and start sending
it. no restart, nothing to apply.

the settings page can't upload the file, so you'll need scp, WinSCP, FileZilla (SFTP)
or similar.

### good to know

- **the first page in the file** is the one TVs open when you press TEXT, so put 100 first
- **coloured buttons**: most editors let you link the red, green, yellow and blue buttons to
  pages (it's called Fastext, or "X/27 links"). use them, people love them
- **subtitles**: a page saved with the "subtitle" flag shows up under the Subtitles button
  on TVs instead of as a normal page
- **graphics**: colours, block graphics, double height, flashing text and hidden "reveal"
  text all work (that's Teletext Level 1)
- **different pages on one channel**: set **Channels → (a channel) → Own teletext pages
  file** to another .t42 file, and that channel sends that one instead of the main one
- **too many pages** makes people wait. pages go round one after another, so a few dozen
  is fine and hundreds gets slow

## pages lulzycast makes for you

these come from your TV guide, so leave their page numbers free:

- **TV guide per channel**: today's programmes, on the page you set in
  **Channels → (a channel) → Teletext guide page** (e.g. 101, 102, 103...)
- **7-day schedule**: an index on **200**, then a page per channel per day after it
  (210-216 for the first channel, 220-226 for the second...). change the page or switch it
  off in **Settings → Teletext**

both update by themselves when the guide changes.

## checking it works

- `lulzycastctl status` on the server shows how many teletext pages each channel is sending
- open a channel in VLC and pick a teletext page, or use a TV or set-top box and press TEXT
