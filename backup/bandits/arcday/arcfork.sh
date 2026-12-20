export PATH=$PATH:/root/.foundry/bin; cd /root/arcday
[ -f anvil.pid ] && kill $(cat anvil.pid) 2>/dev/null
anvil --port 8548 --fork-url https://base.drpc.org --fork-block-number 72331774 --compute-units-per-second 30 --retries 30 --fork-retry-backoff 4000 > anvil.log 2>&1 &
echo $! > anvil.pid; sleep 12
ARC_PROBE_RPC=http://127.0.0.1:8548 ARC_MIN_PROFIT_USD=1 timeout 300 ./target/release/arcrs close --allday 1 2>&1 | head -3 | cut -c1-260
T=0xae9befb9292e3bb8eb350612684ef6181952410e7eb0b3e057efc9290070810f
echo "real winner: from $(cast tx $T from -r https://base.drpc.org) to $(cast tx $T to -r https://base.drpc.org) gas $(cast receipt $T gasUsed -r https://base.drpc.org)"
kill $(cat anvil.pid)
