use crate::client::{InnerClient, Responses};
use crate::codec::FrontendMessage;
use crate::connection::RequestMessages;
use crate::query::command_row_count;
use crate::{Error, SimpleQueryMessage, SimpleQueryRow};
use bytes::Bytes;
use fallible_iterator::FallibleIterator;
use futures_util::Stream;
use log::debug;
use pin_project_lite::pin_project;
use postgres_protocol::message::backend::{CommandCompleteBody, Message};
use postgres_protocol::message::frontend;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll, ready};

/// Information about a column of a single query row.
#[derive(Debug)]
pub struct SimpleColumn {
    name: String,
    type_oid: u32,
    type_modifier: i32,
}

impl SimpleColumn {
    /// Returns the PostgreSQL type OID.
    pub fn type_oid(&self) -> u32 {
        self.type_oid
    }

    /// Returns the type modifier from the row description.
    pub fn type_modifier(&self) -> i32 {
        self.type_modifier
    }

    /// Returns the name of the column.
    pub fn name(&self) -> &str {
        &self.name
    }
}

pub async fn simple_query(client: &InnerClient, query: &str) -> Result<SimpleQueryStream, Error> {
    debug!("executing simple query: {query}");

    let buf = encode(client, query)?;
    let responses = client.send(RequestMessages::Single(FrontendMessage::Raw(buf)))?;

    Ok(SimpleQueryStream {
        responses,
        columns: None,
        command_row_count: None,
    })
}

pub async fn batch_execute(
    client: &InnerClient,
    query: &str,
) -> Result<Option<CommandCompleteBody>, Error> {
    debug!("executing statement batch: {query}");

    let buf = encode(client, query)?;
    let mut responses = client.send(RequestMessages::Single(FrontendMessage::Raw(buf)))?;

    let mut command = None;
    loop {
        match responses.next().await? {
            Message::ReadyForQuery(_) => return Ok(command),
            Message::CommandComplete(body) => command = Some(body),
            Message::EmptyQueryResponse | Message::RowDescription(_) | Message::DataRow(_) => {}
            _ => return Err(Error::unexpected_message()),
        }
    }
}

fn encode(client: &InnerClient, query: &str) -> Result<Bytes, Error> {
    client.with_buf(|buf| {
        frontend::query(query, buf).map_err(Error::encode)?;
        Ok(buf.split().freeze())
    })
}

pin_project! {
    /// A stream of simple query results.
    #[project(!Unpin)]
    pub struct SimpleQueryStream {
        responses: Responses,
        columns: Option<Arc<[SimpleColumn]>>,
        command_row_count: Option<u64>,
    }
}

impl SimpleQueryStream {
    pub(crate) fn from_statement(responses: Responses, statement: &crate::Statement) -> Self {
        let columns = statement.row_description().map(|cols| {
            cols.iter()
                .map(|col| SimpleColumn {
                    name: col.name().to_owned(),
                    type_oid: col.type_().oid(),
                    type_modifier: col.type_modifier(),
                })
                .collect()
        });
        Self {
            responses,
            columns,
            command_row_count: None,
        }
    }

    /// Returns the row count from the last completed command, if present.
    pub fn command_row_count(&self) -> Option<u64> {
        self.command_row_count
    }
}

impl Stream for SimpleQueryStream {
    type Item = Result<SimpleQueryMessage, Error>;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.project();
        match ready!(this.responses.poll_next(cx)?) {
            Message::CommandComplete(body) => {
                let count = command_row_count(&body)?;
                *this.command_row_count = count;
                Poll::Ready(Some(Ok(SimpleQueryMessage::CommandComplete(
                    count.unwrap_or(0),
                ))))
            }
            Message::EmptyQueryResponse => {
                *this.command_row_count = None;
                Poll::Ready(Some(Ok(SimpleQueryMessage::CommandComplete(0))))
            }
            Message::RowDescription(body) => {
                let columns: Arc<[SimpleColumn]> = body
                    .fields()
                    .map(|f| {
                        Ok(SimpleColumn {
                            name: f.name().to_string(),
                            type_oid: f.type_oid(),
                            type_modifier: f.type_modifier(),
                        })
                    })
                    .collect::<Vec<_>>()
                    .map_err(Error::parse)?
                    .into();

                *this.columns = Some(columns.clone());
                Poll::Ready(Some(Ok(SimpleQueryMessage::RowDescription(columns))))
            }
            Message::DataRow(body) => {
                let row = match &this.columns {
                    Some(columns) => SimpleQueryRow::new(columns.clone(), body)?,
                    None => return Poll::Ready(Some(Err(Error::unexpected_message()))),
                };
                Poll::Ready(Some(Ok(SimpleQueryMessage::Row(row))))
            }
            Message::ReadyForQuery(_) => Poll::Ready(None),
            _ => Poll::Ready(Some(Err(Error::unexpected_message()))),
        }
    }
}
