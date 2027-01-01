# Time Status

A compact, public status page for the Time Pi: GNSS lock, PHC and system clock offsets, stability over time, satellites, and how this clock compares to other NTP servers.

<p align="center"><img alt="The whole Time Status page, with the detail sections on" src="/resources/time-status.png" height="auto" width="600"></p>

The whole page in its dark theme, with the detail sections on. The GNSS receiver section (sky view and satellite list) is left out of the picture: where the satellites are at a given moment says roughly where the antenna is.

Python 3 stdlib only (no pip packages, no JS libraries). History is kept in SQLite as 30-second aggregates (lock state and satellite counts per minute): about 10 MB per month, or 25 MB with the detail sections on, kept for 90 days by default. Charts cover the last 10 minutes, 30 minutes, 1, 6 or 24 hours, 7 or 30 days.

## Data sources

| What | Where it comes from |
| --- | --- |
| PHC vs GPS PPS offset, servo state, frequency | `ts2phc` log lines in the journal (needs `ts2phc_logging_level: 6`, the default) |
| System clock vs PHC offset | `phc2sys` log lines (needs `phc2sys_logging_level: 6`), or chrony's PHC refclock (`chronyc sources`, every 15 s) when `chrony_discipline_clock: true` |
| Fix, satellites, C/N₀, DOP, GPS−UTC | `gpsd` JSON on `localhost:2947` (PDOP shows as "TIME mode" when gpsd reports 99.99, i.e. a timing receiver at a fixed position) |
| Constellation time offsets (GPS, Galileo, GLONASS, BeiDou vs UTC(k); Galileo and GLONASS vs GPS) | Median of each healthy satellite's broadcast value in [Galmon](https://galmon.eu)'s `svs.json`, polled every 15 minutes |
| UTC minus each GNSS's broadcast UTC, after the fact | The last day in Section 4 of the latest [BIPM Circular T](https://www.bipm.org/en/time-ftp/circular-t) (monthly), checked every 6 hours |
| Stratum, reference, other NTP servers | `chronyc -h 127.0.0.1` `tracking`, `sources`, `sourcestats` (unprivileged UDP monitoring port); servers configured by hostname show that name (`chronyc -N`), pool members show their IP |

The line under the status at the top is the chain from the antenna to the NTP port: GNSS receiver (gpsd), PHC (ts2phc), system clock (phc2sys, or chrony's PHC refclock) and NTP server (chrony). A stage's dot is red when its source has not reported in the last 10 seconds, amber when it reports but has no fix or is not locked, and green otherwise. The status itself names the first stage that is not as it should be: "NTP service down", "No PPS data from ts2phc", "PHC not locked to PPS", "No system clock data", "System clock not following PHC", "Locked to PPS, no GNSS fix", or "Locked to GNSS". When the page itself gets no answer from the server it says so, dims the values it can no longer vouch for and keeps trying.

The GPS pulse light at the top of the page blinks for every pulse as it arrives: `GET /api/pulse` sends a server-sent event for each GPS pulse that ts2phc timestamps (one servo line in the journal per pulse), with the time the line was logged, the PHC offset and the servo state. The light blinks about half a second after the pulse itself: that is how long the journal takes to hand a new line to a reader. At most `DASH_PULSE_STREAMS` viewers can watch at once (default 8, never more than half of the server's connections; 0 turns it off), and one address can hold at most half of those. Each stream ends after 10 minutes and the browser reconnects; viewers beyond the limit see a light that does not blink and follows the regular status instead.

Everything on the page that has an explanation shows a small circled "i" after its label: hover over it, move the keyboard focus to it, or tap it. Labels, table headings and tiles get a sentence or two. Section and chart titles get a fuller panel: what the chart shows, a key to its marks (line, shaded band, event lines, spikes off the scale, gaps), how to read values off it, and where it applies, one line on the present state. The explanations live there instead of in paragraphs on the page.

### The servers combined as chrony would

On this setup chrony only compares against the internet servers (`noselect`), so it never combines them: "Sources combined" stays 0. The chart "Compared to other NTP servers" has a heavier line that shows what chrony would make of them if it followed them, worked out by the status server from chrony's own figures (`chronyc sources` and `sourcestats`) with the steps and default limits of chrony 4.6's `sources.c`:

1. **One estimate per server.** chrony's own, from the regression over that server's recent samples (`sourcestats`' Offset), so one noisy reading does not move it.
2. **Error bounds.** The estimate plus and minus the server's root distance: half the round trip to its reference clock plus the dispersion, growing with the age of the sample.
3. **Majority.** The stretch of offsets that the most servers' bounds share; more than half must share it. A server whose bounds neither cover that stretch nor lie inside it is a falseticker and is dropped.
4. **The one to follow.** The shortest root distance, a higher stratum counting as 1 ms more each.
5. **Combining.** The others join it unless they are over three times as distant (`combinelimit`) or their frequencies disagree; each counts in proportion to 1 / its root distance.

Not modelled: the memory chrony keeps between updates (it stays with its selected source until another is clearly better, and a source found too distant stays out for a while), and a server that stops answering is left out at once. The bounds are drawn around the estimate, where chrony uses its best single sample.

The value is recorded once a minute, so the line starts when this version is installed. `/api/status` gives the present one as `mix` (`offset`, `sel`, `used`, and `out` with the reason each other server was left out), `/api/history` as `mix`, and the `servers` export as rows named `(combined)`.

The Allan deviation chart does not run along the clock like the others: left to right is an averaging time τ, and the height is how much each oscillator's rate differed from one stretch of that length to the next. It is tagged "All history" because it does not follow the history range, and its hint says how much history it is built from, how long the record has run without a gap, and how much more the next point needs (`adev_info` in `/api/status`). It is computed every 10 minutes from the per-minute mean frequency correction of ts2phc (the NIC oscillator vs GPS) and phc2sys or chrony (the Pi's oscillator vs the PHC) over all stored history (`DASH_RETENTION`). A point at τ needs about 7τ of data, in runs longer than 2τ; gaps of up to 10 minutes (e.g. a restart) are bridged by holding the last frequency, so long τ fills in over weeks. Short τ includes GPS PPS noise and servo action, so the chart also draws an estimated PPS noise floor (√3·σ/τ, from the 24h PHC σ).

"Locked" is about the whole chain, as the status at the top has it. A minute counts as locked when ts2phc reported servo state `s2` for at least half of its samples and the status was "Locked to GNSS" (GNSS fix, PHC and system clock locked, chrony answering) at least half of the times the server looked, which is every 15 seconds. Minutes stored by an older version only had the first test, so the lock percentages and the 30-day strip mix the two until those minutes age out. A day of the strip is drawn faded when less than nine tenths of it is on record. Offset statistics only include samples where the servo was locked.

The "PHC frequency correction" chart is the frequency ts2phc steers the NIC's oscillator by: its drift shows the oscillator's response to temperature, and a step in it shows a servo that had to start over.

The NTP servers in `chrony.conf` (`pool ... noselect` by default) are used for comparison only. The table and the chart give each server's offset as chrony measured it when it last asked; the offsets include network path asymmetry, so up to a few ms is normal. A server's line holds its last reading until the next one, since chrony asks each server only every few minutes.

### Servers without a PHC

On a Pi with a GPS HAT and no PTP NIC, chrony steers the system clock straight from a GPS refclock (e.g. `refclock PPS /dev/pps0 refid PPS`, or gpsd's `SOCK`/`SHM`). Set `DASH_REFCLOCK` (`time_status_refclock` in `config.yml`) to its refid, as shown in `chronyc sources`. The page then charts the system clock vs that refclock, shows frequency in ppm, and counts as locked while chrony has it selected with fresh samples (no older than twice its poll interval). That is checked every 15 s, not per sample, so a slow refclock (`poll 6` or more) stays locked between samples. When something is off the status says which: "No data from the PPS refclock", "PPS refclock not selected", or "Locked to PPS, no GNSS fix" (with the refid in place of PPS). The chain under the status has three stages in this mode: GNSS receiver, system clock, NTP server. The journal isn't read, except for chronyd's lines when the detail sections are on.

ADEV in this mode comes from chrony's frequency estimate, which chrony smooths, so the short-τ end reads better than the raw oscillator.

## Detail sections

Set `time_status_detail: true` (`DASH_DETAIL=1`) to add what the [chrony dashboard](../chrony-dashboard/README.md) shows, in this page's style, plus what the GNSS receiver reports about every satellite and CSV export of the stored history, so one page covers everything:

  - **System clock (chrony):** system time, last and RMS offset, frequency, residual frequency, skew, root delay and dispersion, the selected source with its reach and estimated error, how many sources are combined, and the NMEA offset, each as a live value and (all but system time and reach) a history chart, plus SoC temperature history.
  - **NTP service:** requests received and dropped, clients seen and active in the last hour, and network throughput.
  - **Events:** reboots, chrony restarts, clock steps, changes of the selected source and changes of the headline status, listed and marked with a dashed line on every time chart of this server's own data (not on "Constellation time offsets").
  - **GNSS receiver:** the receiver's own time and how old its last report is, HDOP, VDOP, PDOP, TDOP and GDOP, a sky view, and a list of every satellite in its sky list, heard or not: constellation and number, azimuth, elevation, signal, health and whether it is used in the fix.
  - **Export data:** each stored table as a CSV download, or all of them as one zip file (see [CSV export](#csv-export)).
  - "Last rx" and "Adjusted" columns in the sources table. "Adjusted" is chrony's own copy of the offset, shifted for every correction it has made to the clock since the reading (what `chronyc sources` prints outside the brackets).

| What | Where it comes from |
| --- | --- |
| chrony's tracking values, selected source, NMEA offset | The same `chronyc tracking`, `sources` and `sourcestats` calls as above, every 15 s |
| NTP requests, drops and clients | `chronyc serverstats` and `chronyc clients`, read by the `time-status-ntp` helper service (see Security) |
| Network throughput | `/proc/net/dev`, every interface except `lo` (or those in `DASH_IFACE`) |
| chrony restarts, clock steps, source changes | chronyd's log lines in the journal |
| Reboots | A change of the kernel's boot ID between runs |
| Receiver time, HDOP/VDOP/GDOP, each satellite's number, azimuth, elevation and health | The same `gpsd` reports as above (`TPV` and `SKY`); only kept in memory, never stored |
| Receiver position (only with `time_status_position`) | Latitude, longitude, altitude above mean sea level (`altMSL`) and the error estimates `eph` and `epv` in gpsd's `TPV` reports; only kept in memory, never stored |

It is off by default because it says more about the host than a public page should (reboots, how many clients it serves, how busy its network is). The sky view and satellite list are one more reason: which satellites are overhead, and where in the sky, narrows down where the server is. History is kept every 30 seconds in the same database. Events are only recorded while the service is running, and nothing is carried over from the chrony dashboard's own database.

### Receiver position

Even with the detail sections on, where the receiver is stays off the page. Set `time_status_position: true` (`DASH_POSITION=1`) as well to show its latitude, longitude and altitude above mean sea level, with the receiver's own horizontal and vertical error estimates. That puts the server's coordinates in `/api/status` for everyone who can open the page, whether or not they look at them there, so it is only for a page nobody else can reach. It does nothing without `time_status_detail`, and the values are blank while the receiver has no fix.

### CSV export

With the detail sections on, "Export data" under Settings downloads the stored history as CSV, one table per file: `GET /api/export.csv?data=<name>&range=<range>`, where `<range>` is one of the chart ranges (`10m`, `30m`, `1h`, `6h`, `24h`, `7d`, `30d`) or `all` for everything stored. `GET /api/export.zip?range=<range>` sends all six tables at once, as one zip file holding the same CSV files (the first row of the table on the page). Without the detail sections both addresses answer 404.

| `data=` | One row per | Columns after `time_utc` and `ts` |
| --- | --- | --- |
| `offsets` | clock and 30 s | `clock` (`phc`: PHC vs GPS PPS, `sys`: system clock vs PHC), `samples`, `locked_samples`, then over the locked samples `mean_ns`, `sd_ns`, `min_ns`, `max_ns` (offset) and `freq_ppb` (mean frequency correction) |
| `minutes` | minute | `locked` (1 or 0), `sats_used`, `sats_seen`, `fix` (gpsd's mode: 2 is a 2D fix, 3 a 3D fix), `temp_c` (SoC temperature) |
| `servers` | answer from another NTP server | `server`, `offset_s` (its offset in that sample, as chrony reports it). Rows with the server `(combined)` are the servers combined as chrony would, once a minute |
| `chrony` | 30 s | chrony's tracking values: `sel` (share of polls with a source selected), `combined` (sources combined), `last_s` (last offset, with `last_min_s` and `last_max_s` within the 30 s), `rms_s`, `freq_ppm`, `resid_ppm` (residual frequency), `skew_ppm`, `rdelay_s` and `rdisp_s` (root delay and dispersion), `err_s` (the selected source's estimated error), `nmea_s` and `nmea_sd_s` (NMEA offset and its standard deviation). Then `req_per_s` and `drop_per_s` (NTP requests and drops), `clients` and `active` (seen, and active in the last hour), `rx_bytes_per_s` and `tx_bytes_per_s` (network throughput), `temp_c` (SoC temperature) |
| `gnss` | Galmon poll (15 minutes) | The broadcast constellation time offsets: `gps_utc_ns`, `gst_utc_ns` (Galileo), `glo_utc_ns` and `bds_utc_ns` vs UTC, `gst_gps_ns` and `glo_gps_ns` vs GPS |
| `events` | event | `event` (`reboot`, `chrony restart`, `clock step`, `source` or `status`), `detail` |

  - **Time:** every file starts with `time_utc` (ISO 8601, e.g. `2026-12-30T21:42:30Z`) and `ts` (the same moment in Unix seconds), and rows are oldest first. For `offsets`, `minutes` and `chrony` it is the start of the 30 seconds or minute the row covers.
  - **Units** are in the column names: `_ns`, `_s`, `_ppb`, `_ppm`, `_per_s`, `_bytes_per_s` and `_c` (°C). Numbers are written as stored, not rounded; an empty cell means there was no value (for `mean_ns` and `sd_ns`: no locked samples in those 30 seconds).
  - **Text:** a server stored under a private or LAN address is named `LAN server`. A text cell that begins with `=`, `+`, `-`, `@` or a tab gets a leading apostrophe (a clock step reads `'+0.000012 s`), so a spreadsheet does not take it for a formula.
  - **One at a time:** a second export while one is running gets `503` with a `Retry-After` header. The file is streamed from a read-only database connection of its own, so a large one (90 days of `offsets` is about half a million rows and 55 MB) does not hold up the page or grow the service's memory. A CSV download that is cut off just ends early: there is no length to check it against. A zip that is cut off will not open, since its index comes last. The zip is compressed as it is read and sent, so it is not built in memory or on disk first; a zip and a CSV download share the one slot.

## Installation

Set `time_status_enabled: true` in `config.yml` (and optionally `time_status_title`, e.g. `time.jeffgeerling.com`, and `time_status_refclock` on a server with no PHC), then run the playbook:

```
ansible-playbook main.yml
```

Or manually:

```
sudo mkdir -p /opt/time-status
sudo cp time_status.py index.html /opt/time-status/
sudo cp ../templates/time-status.unit.j2 /etc/systemd/system/time-status.service  # then fill in the {{ }} values
sudo systemctl daemon-reload
sudo systemctl enable --now time-status
```

For the detail sections, also install `../templates/time-status-ntp.unit.j2` as `time-status-ntp.service` and enable it.

## Configuration

Environment variables (set in the systemd unit):

  - `DASH_BIND`: listen address (default all; use `127.0.0.1` behind a local reverse proxy)
  - `DASH_PORT`: HTTP port (default `80`)
  - `DASH_GPSD_PORT`: gpsd port on localhost (default `2947`)
  - `DASH_TITLE`: page heading
  - `DASH_RETENTION`: days of history to keep (default `90`)
  - `DASH_REFCLOCK`: refid of chrony's GPS refclock, for servers with no PHC (see above)
  - `DASH_GALMON_URL`: Galmon JSON to poll for constellation time offsets (default `https://galmon.eu/svs.json`; set to an empty string to disable)
  - `DASH_CIRT_URL`: BIPM directory to check for new Circular T issues (default `https://webtai.bipm.org/ftp/pub/tai/Circular-T/cirt/`; set to an empty string to disable)
  - `DASH_DB`: SQLite path (default `/var/lib/time-status/time-status.db`)
  - `DASH_DETAIL`: set to `1` to show the detail sections (default off)
  - `DASH_POSITION`: set to `1`, together with `DASH_DETAIL`, to show the GNSS receiver's position (default off)
  - `DASH_PULSE_STREAMS`: how many viewers can watch GPS pulses arrive live at once (default `8`; `0` turns the live pulse light off)
  - `DASH_IFACE`: network interfaces to count for throughput, comma-separated (default all except `lo`)
  - `DASH_NTP_STATS`: file the `time-status-ntp` helper writes and the page reads (default `/run/time-status-ntp/stats.json`)

To show a block of text below the stats (e.g. NTP client instructions), put an HTML snippet in `info.html` next to `time_status.py` (the `time_status_info` playbook variable), and restart the service. Scripts and styles in it are blocked by the page's CSP.

The Settings section at the bottom of the page belongs to the viewer, not the server: theme (system, light, dark, or "TrueTime": the front panel of a 1990s GPS time receiver, with a red LED clock and green LCD readouts, carried over from the chrony dashboard), a 12 or 24-hour local clock, and chart times in local time or UTC. They are stored in the browser, with the history range and which fold-out tables were left open, and never sent to the server.

The charts can be read without a mouse: a tap opens a chart's readout and a sideways drag moves it; with the keyboard, Tab reaches each chart and the left and right arrow keys step through its samples (Shift for ten at a time, Escape to close). The page needs a browser from late 2020 or newer (Chrome 86, Firefox 79, Safari 14); the layout uses container queries where the browser has them and falls back to the window's width where it does not.

## Security

The page is meant to face the internet, so it exposes as little as possible:

  - **Fixed routes only:** `/`, `/api/status`, `/api/history?range=10m|30m|1h|6h|24h|7d|30d`, `/api/pulse` and, with the detail sections, `/api/export.csv?data=…&range=…` and `/api/export.zip?range=…` (all exact match: a query string that is not one of the known ones is a 404), `GET`/`HEAD` only. No static file serving, no parameters reach SQL (all queries are fixed strings with bound values; a request only picks one of the known ranges and, for the export, one of the known tables).
  - **Nothing that leaks location or the LAN:** gpsd latitude/longitude are never read (unless `time_status_position` is on), per-satellite PRN/azimuth/elevation are dropped (with a timestamp they'd reveal the antenna's location; kept only with the detail sections), and private-range NTP source addresses show as "LAN server N". Host uptime isn't published.
  - **No chrony admin access:** chronyc talks to the read-only UDP monitoring port, never chronyd's admin socket, so even a compromised dashboard can't change the time being served. `serverstats` and `clients` do need that socket, so with the detail sections on a separate `time-status-ntp` service runs `time_status.py --ntp-stats` as chrony's own user, sandboxed and with no network listener, and writes only five numbers (a timestamp, the two request counters and the two client counts) to a file under `/run` that the page reads. Client addresses never leave that helper, and the process that serves HTTP still has no admin access.
  - **Detail sections are for private pages:** with `time_status_detail` on, the page also publishes reboot times, chrony restarts, NTP load and network throughput, each satellite's number, azimuth and elevation (enough to narrow down where the antenna is), and all of the stored history as CSV. The receiver's coordinates take `time_status_position` on top of that. Leave both off on a page the internet can reach.
  - **Least privilege:** runs as a throwaway `DynamicUser` in a sandboxed unit (`ProtectClock`, `ProtectSystem=strict`, syscall filter, etc.) with only the `systemd-journal` group, for ts2phc/phc2sys offsets. Check with `systemd-analyze security time-status`.
  - **DoS limits:** at most 32 concurrent connections, a 10 s socket timeout, single-flight 30 s caching of DB queries, at most `DASH_PULSE_STREAMS` live pulse streams of 10 minutes each, one CSV export at a time, and `CPUQuota`/`MemoryMax`/`Nice` so a flood can't starve the time daemons. A CDN or reverse proxy in front is still a good idea.
  - **Browser:** strict `Content-Security-Policy` (hash-pinned inline script/style, `connect-src 'self'`, no framing); all API strings are inserted with `textContent`.
  - **Outbound requests:** only the Galmon poll and the BIPM Circular T check (HTTPS, fixed URLs, 30 s timeout); responses are size-capped and only numeric offset fields are kept.
  - **Untrusted input:** gpsd JSON is size-capped, type-checked and range-checked; chronyc and journal fields are length-capped and parsed as numbers before use.

CI runs `pylint`, `bandit` and an HTTP smoke test on the script.

`/api/history` sends `Cache-Control: max-age=30` so a CDN can cache it; `/api/status` is `no-store`, since it's used to estimate the visitor's clock offset.

## Resetting the database

```
sudo systemctl stop time-status
sudo rm -f /var/lib/time-status/time-status.db{,-wal,-shm}
sudo systemctl start time-status
```
