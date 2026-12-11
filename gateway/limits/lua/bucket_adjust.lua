-- Add (or, with a negative amount, remove) tokens from one bucket after a request.
-- Used to reconcile the token-per-minute bucket: we reserve input + max_tokens up front,
-- then give back what the response did not use (or take more if the estimate was low).
--
-- KEYS[1] bucket hash   ARGV: now_ms (0 = server clock), capacity, refill_per_ms, amount
-- Returns the new level (floored).

local now = tonumber(ARGV[1])
if now == 0 then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
local cap, rate, amount = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])

local h = redis.call('HMGET', KEYS[1], 'tokens', 'ts', 'cap')
local tokens, ts, old_cap = tonumber(h[1]), tonumber(h[2]), tonumber(h[3])
if tokens == nil then
  tokens, ts = cap, now
elseif old_cap and cap > old_cap then
  tokens = tokens + (cap - old_cap)
end

tokens = math.min(cap, tokens + math.max(0, now - ts) * rate)
tokens = math.min(cap, tokens + amount)   -- may go negative: the team then waits longer

redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now, 'cap', cap)
redis.call('PEXPIRE', KEYS[1], math.ceil((cap - math.min(tokens, cap)) / rate) + 1000)
return math.floor(tokens)
