# Model CLI login and re-login on the worker

Use this at the first deployment, and whenever an alert or the Ops page says the model is not
logged in (the worker's health check reports `auth`, analysis is paused).

How it is set up: the model CLI runs as its own OS user, `codexrun`, never as the worker's
user. Its login lives on the volume in `/data/codex`, which only `codexrun` can read. The
worker cannot read the login, and the CLI cannot read the worker's settings, keys or private
content. The helper `hub-codex-login` runs the CLI's own login as `codexrun` with a clean
environment; run it as root from the Fly console.

You need: `flyctl` logged in to the organisation, and the account of the model subscription
(you will confirm a code in a browser).

## Log in

1. Make sure the machine is running: `fly status --app <FLY_APP>`. Outside working hours, or
   if it is stopped, start it with `fly machine start <machine id> --app <FLY_APP>` (outside
   working hours it runs the nightly housekeeping and stops after a few minutes: be quick, or
   hold it first: `fly ssh console --app <FLY_APP> -C "touch /data/HOLD"`, then
   `fly machine restart <machine id> --app <FLY_APP>`).
2. Open a shell on the machine: `fly ssh console --app <FLY_APP>`
3. Check the current state: `hub-codex-login status`
4. Log in: `hub-codex-login`
   It prints a web address and a one-time code. Open the address on your computer, sign in to
   the subscription's account, enter the code. The command ends with a success message.
5. Check again: `hub-codex-login status` says logged in. Then
   `/usr/local/lib/hub-model/selftest.sh` (every line PASS).
6. If you created `/data/HOLD` in step 1: `rm /data/HOLD`. Leave the shell with `exit`.
7. Restart the worker so it starts from a clean state:
   `fly machine restart <machine id> --app <FLY_APP>`

## Resume the queue

The worker pauses all claiming after a login or limit problem (30 minutes, doubling up to 4
hours) and then tries one call. To resume at once after logging in:

1. Open the app's **Ops** page as an admin.
2. Press **Resume queue** and confirm.
3. Within 15 minutes the model health line turns healthy and the waiting count goes down.
   If it does not, look at `fly logs --app <FLY_APP>`: lines `model run status=...` show the
   outcome of each call (never any transcript text).

## Do not

- Do not copy the login file anywhere, and do not log in as root without `hub-codex-login`
  (the login would land in root's home, where the CLI's user cannot use it).
- Do not log in with a different account than the subscription's without the owner's decision.
- Do not run `codex` by hand with a transcript or any lead data.

## Done when

`hub-codex-login status` says logged in, the selftest passes, and the Ops page shows the model
health check passing.
