// calendar_fetch.swift — fetch calendar events via EventKit
// Compile once: swiftc bin/calendar_fetch.swift -o bin/calendar_fetch
// Output: JSON array of event objects to stdout
// On denied calendar access: prints `CALENDAR_ERROR: denied` to stderr, exits 2
//
// Usage:
//   calendar_fetch                          # today (default)
//   calendar_fetch --start 2026-10-13 --end 2026-10-17   # Mon–Fri inclusive

import EventKit
import Foundation

// Parse --start / --end args (YYYY-MM-DD, inclusive)
var startArg: String? = nil
var endArg: String? = nil
var args = CommandLine.arguments.dropFirst()
var iter = args.makeIterator()
while let a = iter.next() {
    if a == "--start", let v = iter.next() { startArg = v }
    else if a == "--end",   let v = iter.next() { endArg   = v }
}

let cal = Calendar.current
let dateFmt = DateFormatter()
dateFmt.dateFormat = "yyyy-MM-dd"

func statusName(_ s: EKParticipantStatus) -> String {
    switch s {
    case .accepted:  return "accepted"
    case .declined:  return "declined"
    case .tentative: return "tentative"
    case .pending:   return "pending"
    default:         return "unknown"
    }
}

func roleName(_ r: EKParticipantRole) -> String {
    switch r {
    case .chair:      return "chair"
    case .required:   return "required"
    case .optional:   return "optional"
    case .nonParticipant: return "non-participant"
    default:          return "unknown"
    }
}

func typeName(_ t: EKCalendarType) -> String {
    switch t {
    case .local:        return "local"
    case .calDAV:       return "calDAV"
    case .exchange:     return "exchange"
    case .subscription: return "subscription"
    case .birthday:     return "birthday"
    @unknown default:   return "unknown"
    }
}

func emailOf(_ p: EKParticipant) -> String {
    guard p.url.scheme?.lowercased() == "mailto" else { return "" }
    return p.url.absoluteString
        .replacingOccurrences(of: "mailto:", with: "", options: .caseInsensitive)
        .removingPercentEncoding ?? ""
}

func parseDate(_ s: String, hour: Int) -> Date? {
    guard let d = dateFmt.date(from: s) else { return nil }
    return cal.date(bySettingHour: hour, minute: 0, second: 0, of: d)
}

let store = EKEventStore()
let sema = DispatchSemaphore(value: 0)

store.requestFullAccessToEvents { granted, error in
    guard granted else {
        // Fixed marker: calendar_reader.fetch_events keys "denied" off this exact line.
        fputs("CALENDAR_ERROR: denied\n", stderr)
        if let msg = error?.localizedDescription { fputs("detail: \(msg)\n", stderr) }
        exit(2)
    }

    let startDate: Date
    let endDate: Date

    if let s = startArg, let parsedStart = parseDate(s, hour: 0) {
        startDate = parsedStart
    } else {
        var comps = cal.dateComponents([.year, .month, .day], from: Date())
        comps.hour = 0; comps.minute = 0; comps.second = 0
        startDate = cal.date(from: comps)!
    }

    if let e = endArg, let parsedEnd = parseDate(e, hour: 0) {
        // +1 day so the end date is inclusive
        endDate = cal.date(byAdding: .day, value: 1, to: parsedEnd)!
    } else {
        endDate = cal.date(byAdding: .day, value: 1, to: startDate)!
    }

    let pred = store.predicateForEvents(withStart: startDate, end: endDate, calendars: nil)
    let events = store.events(matching: pred)

    var output: [[String: Any]] = []
    let timeFmt = DateFormatter()
    timeFmt.dateFormat = "HH:mm"
    let isoFmt = ISO8601DateFormatter()

    for ev in events.sorted(by: { $0.startDate < $1.startDate }) {
        var attendeeNames: [String] = []
        if let attendees = ev.attendees {
            attendeeNames = attendees.compactMap { $0.name }.filter { !$0.isEmpty }
        }
        var details: [[String: Any]] = []
        for p in ev.attendees ?? [] {
            details.append([
                "name":    p.name ?? "",
                "email":   emailOf(p),
                "status":  statusName(p.participantStatus),
                "role":    roleName(p.participantRole),
                "is_self": p.isCurrentUser,
            ])
        }
        output.append([
            "title":     ev.title ?? "",
            "start":     timeFmt.string(from: ev.startDate),
            "end":       timeFmt.string(from: ev.endDate),
            "start_iso": isoFmt.string(from: ev.startDate),
            "end_iso":   isoFmt.string(from: ev.endDate),
            "calendar":  ev.calendar.title,
            "all_day":   ev.isAllDay,
            "attendees": attendeeNames,
            "location":  ev.location ?? "",
            "url":       ev.url?.absoluteString ?? "",
            "event_id":  ev.eventIdentifier ?? "",
            "organizer": ev.organizer?.name ?? "",
            "source":    ev.calendar.source?.title ?? "",
            "calendar_type": typeName(ev.calendar.type),
            "attendee_details": details,
        ])
    }

    if let data = try? JSONSerialization.data(withJSONObject: output, options: .prettyPrinted),
       let str = String(data: data, encoding: .utf8) {
        print(str)
    } else {
        print("[]")
    }
    sema.signal()
}

sema.wait()
