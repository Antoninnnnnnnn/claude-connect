# jq -c --arg subject MATHS --arg period A001 --arg sub '' -f estimated_average.jq
def numeric:
  (if type == "number" then .
   elif type == "string" then
     (gsub("^\\s+|\\s+$"; "") | gsub(","; ".") | try tonumber catch null)
   else null end)
  | if type == "number" and isfinite and (isnan | not) then . else null end;

if .ok != true then .
elif (.data.notes | type) != "array" then error("Expected a /grades response")
elif $subject == "" then error("Subject code is required")
else
  . as $input
  | [.data.notes[]
     | select(.subject_code == $subject and ($period == "" or .period_code == $period))
     | select($sub == "" or .sub_subject_code == $sub)
     | . as $note
     | (.grade | numeric) as $grade
     | (.out_of | numeric) as $maximum
     | (.coef | numeric) as $weight
     | (if .non_significant == true then "non_significant"
        elif $grade == null then "non_numeric_grade"
        elif $maximum == null or $maximum <= 0 then "invalid_out_of"
        elif $weight == null or $weight <= 0 then "invalid_coefficient"
        else null end) as $reason
     | {note: $note, reason: $reason, weight: $weight,
        value: (if $reason == null then 20 * $grade / $maximum else null end)}]
    as $checked
  | [$checked[] | select(.reason == null)] as $used
  | {ok: true, data: {
      estimated: true, annee_scolaire: $input.data.annee_scolaire,
      subject_code: $subject, period_code: (if $period == "" then null else $period end),
      scope: (if $period == "" then "school_year" else "period" end),
      sub_subject_code: (if $sub == "" then null else $sub end), out_of: 20,
      estimated_average: (if ($used | length) == 0 then null
        else (([$used[] | .value * .weight] | add) /
              ([$used[].weight] | add) * 100 | round) / 100 end),
      notes_used: ($used | length),
      excluded_notes: [$checked[] | select(.reason != null)
        | {id: .note.id, date: .note.date, name: .note.name,
           grade: .note.grade, out_of: .note.out_of, coef: .note.coef, reason}]
    }}
  + (if $input | has("warnings") then {warnings: $input.warnings} else {} end)
end
