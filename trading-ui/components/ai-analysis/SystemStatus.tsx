'use client';
import React, { useState, useEffect } from 'react';

export default function SystemStatus() {
  const [status, setStatus] = useState<'Connected' | 'Disconnected' | 'Error'>('Disconnected');
  const [message, setMessage] = useState('');

  const checkStatus = async () => {
    try {
      const res = await fetch('http://localhost:8000/api/v1/ai-analysis/status');
      const data = await res.json();
      if (data.status === 'connected') {
        setStatus('Connected');
        setMessage(`Available Tools: ${data.available_tools?.join(', ') || 'None'}`);
      } else {
        setStatus('Error');
        setMessage(data.message || 'Failed to connect');
      }
    } catch (err) {
      setStatus('Disconnected');
      setMessage('Backend unreachable');
    }
  };

  const connectMCP = async () => {
    try {
      await fetch('http://localhost:8000/api/v1/ai-analysis/connect', { method: 'POST' });
      setMessage('Connection attempt started...');
      setTimeout(checkStatus, 2000);
    } catch (err) {
      console.error(err);
    }
  };

  useEffect(() => {
    checkStatus();
  }, []);

  return (
    <div className="p-4 bg-gray-900 border border-gray-700 rounded-lg">
      <h2 className="text-xl font-bold text-white mb-2">Section 5: System Status</h2>
      <div className="flex items-center space-x-4 mb-4">
        <div className={`w-3 h-3 rounded-full ${
          status === 'Connected' ? 'bg-green-500' : status === 'Error' ? 'bg-red-500' : 'bg-gray-500'
        }`} />
        <span className="text-gray-300 font-semibold">{status}</span>
        {status !== 'Connected' && (
          <button 
            onClick={connectMCP}
            className="px-3 py-1 bg-blue-600 hover:bg-blue-700 text-white rounded text-sm transition-colors"
          >
            Connect MCP
          </button>
        )}
      </div>
      <p className="text-sm text-gray-400">{message}</p>
    </div>
  );
}
