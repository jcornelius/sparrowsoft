# Contact form Worker

The form on `/contact/` posts to `https://forms.sparrowsoft.co/contact`. This
Worker checks the fields and emails them to `humans@sparrowsoft.co` with
Cloudflare Email Service. The reply-to is the sender's address, so answering
the email answers them. This folder is excluded from the Jekyll build.

The main site stays on GitHub Pages. `forms.sparrowsoft.co` is a Worker custom
domain, and Cloudflare creates its DNS record on the first deploy.

## How it behaves

- **With JavaScript** the page sends the form with `fetch`, and the Worker
  replies with JSON. The form turns into a thank-you note in place.
- **Without JavaScript** the browser posts the form, and the Worker answers
  with a 303 redirect to `/contact/thanks/`. If something fails, it redirects
  to `/contact/?error=1`.
- **Required:** name, email, annual revenue and message. Company, phone and
  website are optional. Every field has a length cap. A hidden `source` field
  names the page the form was sent from (`contact`, or a landing page id such
  as `general`), and the email shows it.
- **Spam:** a hidden `nickname` field. Bots fill it in and get a fake
  success, and nothing is sent. Posts from origins other than sparrowsoft.co
  are refused. If spam still gets through, add Cloudflare Turnstile.

Settings are in `wrangler.jsonc` under `vars`: `TO`, `FROM`,
`ALLOWED_ORIGINS`, `THANKS_URL` and `ERROR_URL`.

## First-time setup

1. Turn on Email Sending for sparrowsoft.co, in the dashboard (Email → Email
   Sending) or with:

   ```bash
   npx wrangler email sending enable sparrowsoft.co
   ```

   This adds SPF and DKIM records. The domain's mail runs on Google
   Workspace, so read the records it proposes
   (`npx wrangler email sending dns get sparrowsoft.co`) before you accept
   them. Make sure nothing replaces the Google MX records or the existing
   `v=spf1 include:_spf.google.com` record.

2. Deploy:

   ```bash
   cd cloudflare/contact-form
   npm install
   npx wrangler login
   npx wrangler deploy
   ```

3. Send yourself a test from https://sparrowsoft.co/contact/.

## Local testing

```bash
npx wrangler dev --local --var "ALLOWED_ORIGINS:http://localhost:4748"
```

Locally nothing is sent. Wrangler logs each message and saves it under
`.wrangler/tmp/email/`. To point the site at the local Worker, build it with a
config override that sets `contact_endpoint: http://127.0.0.1:8787/contact`.
