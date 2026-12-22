# Changelog

## 2.4.0 (2026-12-22)

### New
- **RDS**: the name, text and programme type of FM stations appear under the frequency and on the phone's lock screen.
- **Band names on the spectrum and the sweep** (ITU Region 1). Can be switched off in Display.
- **Export and import memories** as a file.
- **One card per wireless sensor** with its latest reading, units, age and low-battery warning, instead of an endless list.
- The waterfall keeps its history when the layout changes.
- Demo mode has an FM station with RDS, and the sweep works in it without SoapySDR.

### Security
- With `SDR_DEV_NOAUTH=1`, another web page open in your browser could connect to the panel, including its
  terminal. The Origin check now always applies, and only local host names are accepted (`SDR_HOSTS` adds more).
- If the owner of the tailnet could not be read, any Tailscale login was let in. Now nobody is.

If you use the panel, please update.

### Fixed
- Sweeps with more than 2048 points drew signals slightly off their real frequency.
- Two devices pressing Start at once could open the SDR twice.
- Stopping a recording at the wrong moment could stop the receiver; a second recording left the first one open.
- An audio recording in progress could be deleted.
- After a reconnection, sensors, messages and the log were repeated (and old messages read aloud again).
- The IQ button kept saying "Stop IQ" when the recording had already finished.
- Default memories were in Spanish in every language; some messages were in Spanish in the English interface.
- The uninstaller suggested a command that removed all your `tailscale serve` settings, not only this one.

### Changed
- Sweep shortcuts: only broadcast, amateur, ISM and WiFi bands. Airband, generic VHF/UHF and mobile phone shortcuts are gone.
- The NOAA (137 MHz) memory is now Meteor-M: the NOAA APT satellites were switched off in 2025.
- Removed a debugging option that saved the audio checked by "Find people talking".

## 2.3.1
- First public version in this repository.
