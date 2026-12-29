//! Closed-set domain types.
//!
//! Every type here exists because its absence caused a real incident on
//! 2026-12-29. See docs/REWRITE-DESIGN.md. The rules, restated:
//!
//! * P1 - an unrepresentable state must be unrepresentable, not merely
//!   unexpected. These are enums, never free text.
//! * P2 - attribution is immutable. `Actor` identifies who asked; nothing
//!   in this module offers a way for one actor to become another.
//! * P7 - an unknown state is inert. `RequestState::is_active` matches
//!   exhaustively with no catch-all arm, so adding a variant is a compile
//!   error at every decision point rather than a silent "yes, work on it".

use serde::{Deserialize, Serialize};
use std::fmt;

/// An Audiobookshelf user id. Deliberately not a display name: people get
/// renamed, and the old system keyed on names and lost the history.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct UserId(String);

impl UserId {
    pub fn new(s: impl Into<String>) -> Result<Self, IdError> {
        let s = s.into();
        if s.trim().is_empty() {
            return Err(IdError::Empty);
        }
        // "Everyone" is an audience, never a person. The old schema allowed
        // it as an identity and 2,700 requests became unattributable.
        if s.eq_ignore_ascii_case("everyone") {
            return Err(IdError::ReservedAudienceWord);
        }
        Ok(UserId(s))
    }
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for UserId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum IdError {
    #[error("identity may not be empty")]
    Empty,
    #[error("'Everyone' is an audience, not a person")]
    ReservedAudienceWord,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct FollowId(pub i64);

/// Named background jobs. A closed set so a typo cannot invent a new actor.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobId {
    LibraryReconcile,
    ImportRepair,
}

impl JobId {
    pub fn as_str(self) -> &'static str {
        match self {
            JobId::LibraryReconcile => "library_reconcile",
            JobId::ImportRepair => "import_repair",
        }
    }
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "library_reconcile" => Some(JobId::LibraryReconcile),
            "import_repair" => Some(JobId::ImportRepair),
            _ => None,
        }
    }
}

/// Who asked for a thing. Replaces a free-text column that held, at various
/// times, a person, an audience, a job label and an author's name.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Actor {
    Person(UserId),
    /// A watchlist request. Carries the follow, not the followed author's
    /// name: the follow carries a non-null owner, so every machine request
    /// resolves to a human in one join.
    Watchlist(FollowId),
    Maintenance(JobId),
}

impl Actor {
    /// True only for a real person. The watchlist used to overwrite human
    /// attribution through a last-writer-wins upsert; `claim_over` below is
    /// the rule that replaced it.
    pub fn is_person(&self) -> bool {
        matches!(self, Actor::Person(_))
    }

    /// Whether `self` (an incoming write) may replace `current` as the
    /// recorded author.
    ///
    /// A machine never acquires authorship. A person may claim a row owned
    /// by a machine, but never displaces another person.
    pub fn may_claim_over(&self, current: &Actor) -> bool {
        self.is_person() && !current.is_person()
    }

    pub fn kind_str(&self) -> &'static str {
        match self {
            Actor::Person(_) => "person",
            Actor::Watchlist(_) => "watchlist",
            Actor::Maintenance(_) => "maintenance",
        }
    }
}

/// Who a book is *for*. A separate type from `Actor` on purpose: `Everyone`
/// is a valid answer here and never a valid answer to "who asked".
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Audience {
    Everyone,
    Person(UserId),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RequestState {
    Requested,
    Searching,
    Found,
    Downloading,
    Imported,
    NotFound,
    /// Deliberately given up on: a title that is not a real audiobook, or a
    /// follow that was retired. Distinct from NotFound, which may retry.
    Retired,
    /// Set aside pending human review. Never worked on. 2,288 rows were
    /// archived on 2026-12-29 and the old code reactivated all of them
    /// within minutes because its status filters were written as
    /// `NOT IN (...)` - an unlisted state meant "active".
    Archived,
}

impl RequestState {
    /// Whether the pipeline may act on a request in this state.
    ///
    /// Exhaustive by construction. There is no `_ =>` arm, so a new variant
    /// will not compile until someone decides, explicitly, whether it is
    /// work. That is the entire point (P7).
    pub fn is_active(self) -> bool {
        match self {
            RequestState::Requested => true,
            RequestState::Searching => true,
            RequestState::Found => true,
            RequestState::Downloading => true,
            RequestState::Imported => false,
            RequestState::NotFound => false,
            RequestState::Retired => false,
            RequestState::Archived => false,
        }
    }

    /// Terminal unless a person intervenes.
    pub fn is_terminal(self) -> bool {
        match self {
            RequestState::Requested
            | RequestState::Searching
            | RequestState::Found
            | RequestState::Downloading => false,
            RequestState::Imported | RequestState::Retired | RequestState::Archived => true,
            RequestState::NotFound => false,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            RequestState::Requested => "requested",
            RequestState::Searching => "searching",
            RequestState::Found => "found",
            RequestState::Downloading => "downloading",
            RequestState::Imported => "imported",
            RequestState::NotFound => "not_found",
            RequestState::Retired => "retired",
            RequestState::Archived => "archived",
        }
    }

    pub fn parse(s: &str) -> Option<Self> {
        Some(match s {
            "requested" => RequestState::Requested,
            "searching" => RequestState::Searching,
            "found" => RequestState::Found,
            "downloading" => RequestState::Downloading,
            "imported" => RequestState::Imported,
            "not_found" => RequestState::NotFound,
            "retired" => RequestState::Retired,
            "archived" => RequestState::Archived,
            _ => return None,
        })
    }

    pub const ALL: [RequestState; 8] = [
        RequestState::Requested,
        RequestState::Searching,
        RequestState::Found,
        RequestState::Downloading,
        RequestState::Imported,
        RequestState::NotFound,
        RequestState::Retired,
        RequestState::Archived,
    ];
}

#[cfg(test)]
mod tests {
    use super::*;

    fn person(s: &str) -> Actor {
        Actor::Person(UserId::new(s).unwrap())
    }

    #[test]
    fn everyone_is_not_a_person() {
        assert_eq!(UserId::new("Everyone"), Err(IdError::ReservedAudienceWord));
        assert_eq!(UserId::new("everyone"), Err(IdError::ReservedAudienceWord));
        assert_eq!(UserId::new("  "), Err(IdError::Empty));
        assert!(UserId::new("abs-user-123").is_ok());
    }

    /// The 2026-12-29 failure, as a test: the watchlist must never take
    /// credit for a request a person made.
    #[test]
    fn machine_never_claims_from_person() {
        let human = person("abs-user-1");
        let bot = Actor::Watchlist(FollowId(7));
        let job = Actor::Maintenance(JobId::LibraryReconcile);

        assert!(!bot.may_claim_over(&human));
        assert!(!job.may_claim_over(&human));
        assert!(!bot.may_claim_over(&job));
        assert!(!job.may_claim_over(&bot));
    }

    #[test]
    fn person_claims_machine_but_not_another_person() {
        let a = person("abs-user-1");
        let b = person("abs-user-2");
        let bot = Actor::Watchlist(FollowId(7));

        assert!(a.may_claim_over(&bot));
        assert!(!b.may_claim_over(&a));
        assert!(!a.may_claim_over(&a.clone()));
    }

    #[test]
    fn archived_and_retired_are_never_work() {
        assert!(!RequestState::Archived.is_active());
        assert!(!RequestState::Retired.is_active());
        assert!(!RequestState::Imported.is_active());
    }

    #[test]
    fn state_round_trips_through_text() {
        for s in RequestState::ALL {
            assert_eq!(RequestState::parse(s.as_str()), Some(s), "{s:?}");
        }
        assert_eq!(RequestState::parse("wanted"), None);
        assert_eq!(RequestState::parse(""), None);
    }

    #[test]
    fn audience_and_actor_do_not_interchange() {
        // Compile-time really, but assert the one overlap is closed:
        // an audience of Everyone has no Actor equivalent.
        let aud = Audience::Everyone;
        match aud {
            Audience::Everyone => {}
            Audience::Person(_) => panic!(),
        }
        assert!(UserId::new("Everyone").is_err());
    }
}
