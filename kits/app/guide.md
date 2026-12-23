# App kit

Start from the production starter already in the project: Next.js web, Fastify API, Postgres, sign-in, rate limits,
secure cookies, health checks and a component library. Read `AGENTS.md` first and follow it. Keep its protections.

- Every person sees only their own data. Another person's item answers 404. Test this for every route that takes an id.
- Every input is validated on the server. Every list is paged. Every write is safe to send twice.
- Schema changes are migrations, made the way `AGENTS.md` says.
- A new user reaches something useful within a minute. The empty first screen shows them how.
- Replace the starter's look completely: its theme, type, shell and words must become this product's.
- `scripts/serve.sh`, `scripts/production-check.sh` and `launch.sh` belong to the factory. Leave them working.
- Email and payments have no account behind them. Build so the product is complete without them, and say in the README
  what the owner must connect.
