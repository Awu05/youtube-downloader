# Zoom sign-in for scheduled joins

## Intent

Some Zoom meetings only admit signed-in Zoom users. Scheduled joins run while the
owner is away, so nobody is there to sign in through the preview. The recorder
should keep a Zoom sign-in between meetings and use it for the joins that need it.

## Goals

- Sign in to Zoom once, from the dashboard, through the existing remote preview.
  Any method Zoom offers (password, Google/Microsoft single sign-on, two-factor
  codes) has to work, because a person does it.
- Joins marked **Join signed in** open already signed in, including scheduled
  joins hours or days later.
- Joins not marked keep today's behavior: a fresh, empty browser that joins as
  an anonymous guest with the typed display name.
- The owner can see whether a sign-in is saved, and can remove it.

## Non-goals

- Storing or typing the Zoom password. It breaks on single sign-on, two-factor
  codes and captchas, and it stores the real password.
- Detecting when Zoom has expired the session ahead of time. The join reports it
  when it happens.
- More than one Zoom account.

## Anti-goals

- A signed-in profile leaking into guest joins. Guest joins must never carry the
  account.
- Silently joining as a guest when the owner asked for a signed-in join.

## Approaches

- **A. One saved browser profile (chosen).** Keep a persistent Chromium profile
  in the worker's settings folder, and use it only for signed-in joins and the
  sign-in session. This survives two-factor and single sign-on, and it's the
  simplest option. Cost: the folder holds a working Zoom login (Chromium on a
  server stores cookies effectively unencrypted), and cache and Zoom settings
  carry over between signed-in meetings.
- **B. Copy only Zoom's login cookies** into each fresh profile. Rejected: Zoom
  keeps some login state outside cookies, so it may not stay signed in, and it
  needs a cookie write-back after every meeting. Its exposure is no better
  than A's.
- **C. Save the password and automate the login form.** Rejected (see non-goals).

## Design (as decided)

- **Saved profile:** `<config_dir>/zoom-profile/` (`/data/zoom-profile`, which is
  `zoom-settings/zoom-profile/` on the host), created with mode 0700.
- **Sign in to Zoom:** a new button opens a session in the saved profile on
  `https://zoom.us/signin`, with the usual preview and remote input. The owner
  finishes signing in, then clicks **Done**, which closes the browser and keeps
  the profile. Recording controls are hidden during this session.
- **Join signed in:** a checkbox on the join form and in the edit dialog. It's
  stored as a new `JoinOptions.signed_in` field (default false, so existing
  schedule files still load) and shown in the scheduled-join summary and title.
  It applies to automatic, manual and scheduled joins alike.
- **Saved sign-in status:** the panel shows whether a profile is saved, from
  `state()` (`zoom_signed_in`: the profile folder exists and isn't empty).
  **Sign out of Zoom** deletes the folder. Both refuse while the saved profile
  is open in the browser.
- **Expired session:** the join automation recognizes Zoom's sign-in page. It
  reports "Zoom wants a signed-in account. Sign in through the preview." and the
  join waits there. Signing in through the preview in that state saves the new
  login to the profile.
- **Signed-in joins with no saved sign-in:** a signed-in join with no saved profile
  is accepted (the profile is simply empty), and lands on the sign-in page as
  above. Scheduling such a join shows a warning on the panel, not an error, so a
  join can be set up before signing in.

## Constraints

- The worker runs one browser at a time, so a scheduled join that comes due
  during a sign-in session waits, as it already does for any open session.
- After a container restart Chromium can refuse a profile whose lock files name
  the old container. Since the worker is the only user of the profile, delete
  `Singleton*` lock files before launching it.
- The launch page (`join.html`) is written into the profile folder today. It has
  to move to a per-launch temporary folder so it doesn't land in the saved
  profile.
- READMEs need a note that `zoom-settings/zoom-profile/` holds a working Zoom
  login and should be protected like a password.

## Left to the builder

- Exact wording and layout of the sign-in controls in the panel.
- How the automation recognizes the sign-in page (URL path and page text).
