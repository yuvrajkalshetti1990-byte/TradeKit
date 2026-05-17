'use client';
import React, { useState } from 'react';

interface Props {
  data: string | null;
}

export default function RawMCPResponse({ data }: Props) {
  const [isOpen, setIsOpen] = useState(false);

  return (
    <div className="p-4 bg-gray-900 border border-gray-700 rounded-lg">
      <div className="flex justify-between items-center cursor-pointer" onClick={() => setIsOpen(!isOpen)}>
        <h2 className="text-xl font-bold text-white">Section 4: Raw MCP Response</h2>
        <span className="text-gray-400">{isOpen ? '▼' : '▶'}</span>
      </div>
      
      {isOpen && (
        <div className="mt-4 bg-black p-4 rounded overflow-auto max-h-96">
          <pre className="text-xs text-green-400 whitespace-pre-wrap">
            {data ? data : 'No raw data available yet. Click "Analyze" in the summary section.'}
          </pre>
        </div>
      )}
    </div>
  );
}
