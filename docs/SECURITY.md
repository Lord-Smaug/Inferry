# Security

- **Local by default.** Inferry listens on this machine only and asks for no key.
- **With a key**, the models, the dashboard and `/metrics` need it. `/health` and the empty dashboard page stay open. How to set
  one: [Configuration](CONFIGURATION.md#keys-and-the-network).
- **No TLS.** Keys and prompts cross the network in the clear. Across an untrusted network put a reverse proxy with TLS in
  front.
- **Clients with a valid key are trusted.** They can fill the queue and use the GPU as long as they like.
- **`config.yaml` is trusted.** It names programs that Inferry starts: whoever can write it can run commands as your user.
- **Engines have no protection of their own from Inferry.** Keep them on 127.0.0.1.

## Without a key

Where no key is set, requests under an unknown domain name are refused, so that a web page cannot reach Inferry through
your browser by DNS rebinding. IP addresses, one-word names and `.local`, `.lan`, `.internal` and `.home.arpa` names
always work. Add others to `allowed_hosts`. Web pages of other sites cannot send requests either.

## Guessing keys

After 10 different wrong keys within 10 minutes an address gets a 429 `too_many_wrong_keys` for the
next 10 minutes, even with the right key. Repeating one outdated key does not count, and a key already used from that
address keeps working, so one client does not lock out the others behind the same proxy or on the same machine. All of
this is set in `server.key_guard`; `max_wrong_keys: null` turns it off. Behind a reverse proxy all clients share one
address, so limit the rate of requests there too.

## Floods

Requests without a valid key are turned away before their body is read, at most 30 different refusals a minute
go into the history, and idle connections are closed after 2 minutes. A client with a valid key is trusted: it can fill
the queue up to `max_queue_depth`. To admit only some addresses, use `IPAddressAllow` in the systemd unit or a firewall.

## What is stored

Prompts, answers and recordings are never stored. `var/inferry.db` keeps the time, model, client, result and token
counts of each request for 14 days, and short event and error messages; an engine may quote part of a request in its
error text.
