'use client';
import React, { useState } from 'react';

interface Props {
  onAnalyze: (symbol: string, interval: string) => void;
  isLoading: boolean;
}

export default function MarketSummary({ onAnalyze, isLoading }: Props) {
  const [symbol, setSymbol] = useState('NSE:NIFTY');
  const [interval, setInterval] = useState('1d');

  return (
    <div className="p-4 bg-gray-900 border border-gray-700 rounded-lg">
      <h2 className="text-xl font-bold text-white mb-4">Section 1: Market Summary</h2>
      
      <div className="flex flex-col sm:flex-row space-y-2 sm:space-y-0 sm:space-x-4 items-end">
        <div className="flex flex-col flex-1">
          <label className="text-xs text-gray-400 mb-1">Symbol</label>
          <input 
            type="text" 
            value={symbol}
            onChange={(e) => setSymbol(e.target.value)}
            className="bg-gray-800 border border-gray-600 text-white p-2 rounded focus:outline-none focus:border-blue-500"
            placeholder="e.g. NSE:NIFTY"
          />
        </div>
        
        <div className="flex flex-col">
          <label className="text-xs text-gray-400 mb-1">Interval</label>
          <select 
            value={interval}
            onChange={(e) => setInterval(e.target.value)}
            className="bg-gray-800 border border-gray-600 text-white p-2 rounded focus:outline-none focus:border-blue-500"
          >
            <option value="1m">1m</option>
            <option value="5m">5m</option>
            <option value="15m">15m</option>
            <option value="1h">1h</option>
            <option value="1d">1d</option>
          </select>
        </div>

        <button 
          onClick={() => onAnalyze(symbol, interval)}
          disabled={isLoading}
          className="bg-gradient-to-r from-blue-600 to-purple-600 hover:from-blue-700 hover:to-purple-700 disabled:opacity-50 text-white font-bold py-2 px-6 rounded transition-colors h-[42px]"
        >
          {isLoading ? 'Analyzing...' : 'Analyze'}
        </button>
      </div>
    </div>
  );
}
