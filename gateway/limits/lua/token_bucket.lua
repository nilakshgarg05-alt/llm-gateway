-- Atomic multi-bucket token bucket.
-- Checks every bucket first; takes from all of them only if every one has room.
-- So a request denied by one limit never uses up another limit.
--
-- KEYS[i]          bucket hash (fields: tokens, ts)
-- ARGV[1]          now in ms (0 = use the Redis server clock, the same for every gateway replica)
-- ARGV[2 + 4(i-1)] capacity          (max tokens)
-- ARGV[3 + 4(i-1)] refill per ms
-- ARGV[4 + 4(i-1)] cost              (tokens this request takes)
-- ARGV[5 + 4(i-1)] floor             (tokens that must stay in the bucket; used for priority reserve)
--
-- Returns {allowed, denied_index, retry_after_ms, level_1, level_2, ...}

local now = tonumber(ARGV[1])
if now == 0 then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local n = #KEYS
local levels, caps, rates, costs = {}, {}, {}, {}
local denied, retry_ms = 0, 0

for i = 1, n do
  local base = 1 + (i - 1) * 4
  local cap = tonumber(ARGV[base + 1])
  local rate = tonumber(ARGV[base + 2])
  local cost = tonumber(ARGV[base + 3])
  local floor = tonumber(ARGV[base + 4])

  local h = redis.call('HMGET', KEYS[i], 'tokens', 'ts', 'cap')
  local tokens = tonumber(h[1])
  local ts = tonumber(h[2])
  local old_cap = tonumber(h[3])
  if tokens == nil then
    tokens, ts = cap, now
  elseif old_cap and cap > old_cap then
    tokens = tokens + (cap - old_cap)  -- limit was raised: the extra room is usable at once
  end
  tokens = math.min(cap, tokens + math.max(0, now - ts) * rate)

  levels[i], caps[i], rates[i], costs[i] = tokens, cap, rate, cost

  local need = cost + floor
  if tokens < need then
    if denied == 0 then denied = i end
    local wait = math.ceil((need - tokens) / rate)
    if wait > retry_ms then retry_ms = wait end
  end
end

if denied == 0 then
  for i = 1, n do
    levels[i] = levels[i] - costs[i]
    redis.call('HSET', KEYS[i], 'tokens', levels[i], 'ts', now, 'cap', caps[i])
    -- once the bucket would be full again, the key can expire (missing = full)
    redis.call('PEXPIRE', KEYS[i], math.ceil(caps[i] / rates[i]) + 1000)
  end
end

local out = {denied == 0 and 1 or 0, denied, retry_ms}
for i = 1, n do out[#out + 1] = math.floor(levels[i]) end
return out
