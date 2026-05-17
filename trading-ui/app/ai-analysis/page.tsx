'use client';
import React, { useState } from 'react';
import MarketSummary from '../../components/ai-analysis/MarketSummary';
import TradingViewOutput from '../../components/ai-analysis/TradingViewOutput';
import AIInterpretation from '../../components/ai-analysis/AIInterpretation';
import RawMCPResponse from '../../components/ai-analysis/RawMCPResponse';
import SystemStatus from '../../components/ai-analysis/SystemStatus';

export default function AIAnalysisPage() {
  const [isLoading, setIsLoading] = useState(false);
  const [analysisData, setAnalysisData] = useState<any>(null);
  const [rawResponse, setRawResponse] = useState<string | null>(null);

  const handleAnalyze = async (symbol: string, interval: string) => {
    setIsLoading(true);
    setAnalysisData(null);
    setRawResponse(null);

    try {
      const res = await fetch(`http://localhost:8000/api/v1/ai-analysis/analysis?symbol=${encodeURIComponent(symbol)}&interval=${interval}`);
      const data = await res.json();
      
      if (data.status === 'success') {
        setRawResponse(data.data);
        try {
          // Attempt to parse JSON if the tool returns a JSON string
          const parsed = JSON.parse(data.data);
          setAnalysisData(parsed);
        } catch (e) {
          // If not JSON, we just leave analysisData null or treat it differently
          console.warn('Could not parse MCP response as JSON', e);
        }
      } else {
        setRawResponse(`Error: ${data.message}`);
      }
    } catch (err: any) {
      setRawResponse(`Network Error: ${err.message}`);
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-black text-white p-6 pb-24">
      <div className="max-w-6xl mx-auto space-y-6">
        
        <div className="mb-8">
          <h1 className="text-3xl font-extrabold bg-clip-text text-transparent bg-gradient-to-r from-blue-400 to-purple-600 mb-2">
            AI Analysis (Isolated)
          </h1>
          <p className="text-gray-400 text-sm">
            This module provides standalone technical analysis via the TradingView MCP integration. 
            It is completely isolated from the live trading engine.
          </p>
        </div>

        {/* Section 5: System Status */}
        <SystemStatus />

        {/* Section 1: Market Summary */}
        <MarketSummary onAnalyze={handleAnalyze} isLoading={isLoading} />

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* Section 2: TradingView Output */}
          <TradingViewOutput data={analysisData} />

          {/* Section 3: AI Interpretation */}
          <AIInterpretation />
        </div>

        {/* Section 4: Raw MCP Response */}
        <RawMCPResponse data={rawResponse} />
        
      </div>
    </div>
  );
}
