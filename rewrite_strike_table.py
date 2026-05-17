import re

with open('trading-ui/components/StrikePricesTable.tsx', 'r') as f:
    content = f.read()

# 1. Remove projectIndicatorsFromSelectedPrice
content = re.sub(r'function projectIndicatorsFromSelectedPrice\([\s\S]*?^}\n*', '', content, flags=re.MULTILINE)

# 2. Replace the inside of StrikePricesTable up to the `if (!mounted)`
new_body = """
const StrikePricesTable = ({ className = "" }: { className?: string }) => {
  const [mounted, setMounted] = useState(false);
  const [showManualPopup, setShowManualPopup] = useState(false);
  const [manualPopupData, setManualPopupData] = useState<{strike: string; ce: string; pe: string; spot: string} | null>(null);

  const [engineRunning, setEngineRunning] = useState<boolean | null>(null);
  const [engineStrikes, setEngineStrikes] = useState<StrikeRow[]>([]);
  const [selectedStrike, setSelectedStrike] = useState<number | null>(null);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    const fetchEngineSnapshot = async () => {
      try {
        const res = await fetch('/api/v1/strategy/table-snapshot?index=NIFTY');
        const data = await res.json();
        
        if (!data || data.status === 'engine_down') {
          setEngineRunning(false);
          setEngineStrikes([]);
          return;
        }

        if (data.status === 'success' && data.data) {
          // No warming up check needed if table-snapshot handles it, but we assume if we get data, it's running
          setEngineRunning(true);
          if (data.data.strikes?.length > 0) {
            const mapped: StrikeRow[] = data.data.strikes.map((s: any) => ({
              strike:     s.strike,
              cIV:        0,
              open:       s.open,
              ltp:        s.ltp,
              ce:         s.ce,
              pe:         s.pe,
              change:     s.change,
              lead:       s.ce >= s.pe ? 'CE ▲ ↑' : 'PE ▼ ↓',
              cDelta:     0,
              cVolume:    '—',
              regime:     s.regime,
              indReg:     s.indReg,
              tMode:      s.tMode,
              tType:      s.tType,
              isATM:      s.isATM,
              indicators: {
                rsi:      s.indicators?.rsi     ?? null,
                roc:      s.indicators?.roc     ?? null,
                adx:      s.indicators?.adx     ?? null,
                plusDI:   s.indicators?.plusDI  ?? null,
                minusDI:  s.indicators?.minusDI ?? null,
                chop:     s.indicators?.chop    ?? null,
              },
              indicatorSource: 'engine',
            }));
            setEngineStrikes(mapped);
          } else {
            setEngineStrikes([]);
          }
        }
      } catch (err) {
        setEngineRunning(false);
        setEngineStrikes([]);
      }
    };
    fetchEngineSnapshot();
    const interval = setInterval(fetchEngineSnapshot, 3000);
    return () => clearInterval(interval);
  }, []);

  if (!mounted) {
"""

content = re.sub(r'const StrikePricesTable = \(\{ className = "" \}: \{ className\?: string \}\) => \{[\s\S]*?if \(!mounted\) \{', new_body, content, count=1)

# 3. Handle the render part (remove complex indicator logic, show offline state)
render_start = """
  if (engineRunning === false) {
    return (
      <div className={`border border-gray-700 bg-[#020617] rounded-md overflow-hidden ${className} flex items-center justify-center p-12`}>
        <div className="text-gray-400 text-lg font-semibold flex flex-col items-center">
          <span className="text-4xl mb-3">💤</span>
          Engine offline
        </div>
      </div>
    );
  }

  const visibleStrikeData = centerStrikeRows(engineStrikes, selectedStrike);
  const selectedStrikeRow = selectedStrike !== null
    ? engineStrikes.find((row) => Number(row.strike) === selectedStrike)
    : engineStrikes.find((row) => row.isATM);
    
  const displayedIndicators = selectedStrikeRow?.indicators || EMPTY_INDICATORS;
  const indicatorLabel = 'ENGINE INDICATORS';
  const indicatorHint = null;

  return (
    <div className={`border border-gray-700 bg-[#020617] rounded-md overflow-hidden ${className}`}>
"""

content = re.sub(r'  const selectedStrikeRow = selectedStrike !== null[\s\S]*?return \(\n    <div className=\{`border border-gray-700 bg-\[#020617\] rounded-md overflow-hidden \$\{className\}`\}>\n', render_start, content, count=1)

with open('trading-ui/components/StrikePricesTable.tsx', 'w') as f:
    f.write(content)
