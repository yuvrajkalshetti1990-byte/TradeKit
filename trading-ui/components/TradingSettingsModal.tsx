'use client'

import React, { useState } from 'react';
import BrokerRoutingSettings from './BrokerRoutingSettings';
import AutomationSettings from './AutomationSettings';
import RiskLimitsSettings from './RiskLimitsSettings';
import AiSettingsPanel from './ai-intel/AiSettingsPanel';

interface TradingSettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
}

// Phase 1 (frontend IA redesign): the dead/misleading tabs — Broker API, Chart
// API, Trading Rules, Notifications — were removed. Their controls had no runtime
// consumer (Chart/Notifications/Trading-Rules wrote localStorage nothing reads;
// Broker API duplicated the accounts CRUD in the Broker Routing tab). The global
// footer Save (POST /auth/credentials for every field) and its "saved locally and
// encrypted" text went with them. The three remaining tabs each own their Save +
// backend endpoint. Default tab is Broker Routing — the real execution-config hub.
//
// Note: removing the Broker API tab drops the only UI writer of Fyers app
// credentials (FYERS_CLIENT_ID/FYERS_SECRET_KEY) to .env via POST /auth/credentials.
// That endpoint is UNCHANGED. The supported bootstrap path is manual .env setup —
// see README "Environment Variables". These are set-once values; .env is the
// documented authority (CLAUDE.md → Fyers Auth).
const TradingSettingsModal = ({ isOpen, onClose }: TradingSettingsModalProps) => {
  const [activeTab, setActiveTab] = useState<'routing' | 'risk' | 'automation' | 'ai'>('routing');

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 p-4">
      <div className="bg-[#1e293b] rounded-lg border border-gray-700 w-full max-w-4xl max-h-[95dvh] sm:max-h-[90vh] overflow-hidden flex flex-col">
        {/* Header */}
        <div className="flex items-center justify-between p-6 border-b border-gray-700">
          <h2 className="text-xl font-bold text-white flex items-center gap-2">
            ⚙️ Trading Platform Settings
          </h2>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-white transition-colors text-xl"
          >
            ✕
          </button>
        </div>

        <div className="flex flex-col sm:flex-row sm:h-[600px] overflow-hidden">
          {/* Sidebar — horizontal scroll on mobile, vertical on desktop */}
          <div className="w-full sm:w-64 bg-[#111827] sm:border-r border-b sm:border-b-0 border-gray-700 p-2 sm:p-4">
            <nav className="flex sm:flex-col gap-1 overflow-x-auto sm:overflow-x-visible">
              {[
                { id: 'routing', label: '🔀 Broker Routing' },
                { id: 'risk', label: '⚠️ Risk Limits' },
                { id: 'automation', label: '⏱️ Automation' },
                { id: 'ai', label: '🤖 AI' }
              ].map((tab) => (
                <button
                  key={tab.id}
                  onClick={() => setActiveTab(tab.id as typeof activeTab)}
                  className={`flex-shrink-0 sm:w-full text-left px-3 py-2 rounded-md text-sm transition-colors whitespace-nowrap ${
                    activeTab === tab.id
                      ? 'bg-blue-600 text-white'
                      : 'text-gray-400 hover:text-white hover:bg-gray-700'
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </nav>
          </div>

          {/* Content */}
          <div className="flex-1 p-4 sm:p-6 overflow-y-auto">
            {/* Broker Accounts & Routing Tab */}
            {activeTab === 'routing' && <BrokerRoutingSettings />}

            {/* Risk Limits Tab — the single persisted LIVE risk authority */}
            {activeTab === 'risk' && <RiskLimitsSettings />}

            {/* Automation Tab */}
            {activeTab === 'automation' && <AutomationSettings />}

            {/* AI Tab */}
            {activeTab === 'ai' && <AiSettingsPanel />}
          </div>
        </div>

        {/* Footer — Close only. Each tab owns its own Save (hitting the correct
            endpoint); there is no global Save. */}
        <div className="border-t border-gray-700 p-6 flex items-center justify-end">
          <button
            onClick={onClose}
            className="px-4 py-2 bg-gray-600 hover:bg-gray-700 text-white rounded-md transition-colors"
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
};

export default TradingSettingsModal;
