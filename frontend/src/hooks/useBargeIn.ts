import { useState } from 'react'

/** Device preference key, shared by every PCC mic. */
export const BARGE_IN_KEY = 'agent-barge-in'

/** Talk over replies: off unless the person turned it on (fleet voice
 * controls, agent-standard/voice.md). Read by every PCC mic, set from the
 * desktop composer and the mobile ⋯ sheet. */
export function bargeInOn(): boolean {
  return localStorage.getItem(BARGE_IN_KEY) === 'on'
}

export function useBargeIn(): [boolean, () => void] {
  const [bargeIn, setBargeIn] = useState(bargeInOn)
  const toggle = () => {
    setBargeIn((on) => {
      localStorage.setItem(BARGE_IN_KEY, on ? 'off' : 'on')
      return !on
    })
  }
  return [bargeIn, toggle]
}
