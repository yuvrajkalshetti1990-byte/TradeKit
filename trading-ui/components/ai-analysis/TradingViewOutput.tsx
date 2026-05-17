'use client';
import React from 'react';

interface Props {
  data: any;
}

export default function TradingViewOutput({ data }: Props) {
  return (
    <div className="p-4 bg-gray-900 border border-gray-700 rounded-lg">
      <h2 className="text-xl font-bold text-white mb-4">Section 2: TradingView MCP Output</h2>
      
      {data ? (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
          {Object.entries(data).slice(0, 8).map(([key, value]) => (
            <div key={key} className="bg-gray-800 p-3 rounded border border-gray-700">
              <div className="text-xs text-gray-400 font-mono mb-1">{key}</div>
              <div className="text-sm text-white font-semibold">{String(value)}</div>
            </div>
          ))}
          {Object.keys(data).length > 8 && (
            <div className="col-span-full mt-2 text-xs text-gray-500 text-center">
              (Showing first 8 metrics. See Raw MCP Response for all data.)
            </div>
          )}
        </div>
      ) : (
        <div className="text-gray-500 text-sm">No analysis data loaded.</div>
      )}
    </div>
  );
}
