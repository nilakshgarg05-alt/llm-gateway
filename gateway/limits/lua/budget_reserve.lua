-- Atomically reserve the worst-case cost of a request against a team's budget.
-- Check and increment happen in one step, so concurrent requests cannot overshoot.
--
-- KEYS[1] spend counter for the period (integer micro-dollars)
-- ARGV[1] limit (micro-dollars)   ARGV[2] amount to reserve   ARGV[3] key TTL in seconds
-- Returns {allowed, spent_after}

local limit, reserve, ttl = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local spent = tonumber(redis.call('GET', KEYS[1]) or '0')

if spent >= limit or spent + reserve > limit then
  return {0, spent}
end

local new = redis.call('INCRBY', KEYS[1], reserve)
redis.call('EXPIRE', KEYS[1], ttl)
return {1, new}
